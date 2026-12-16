"""Оркестратор: один запуск = один (или CARS_PER_RUN) новый эпизод.

Шаги: выбрать машину -> распарсить -> сценарий -> озвучка -> субтитры -> видео
       -> (опц.) загрузка на YouTube -> обновить state -> (опц.) RSS.
Запуск: python -m src.main   (продакшн)
        python -m src.main --test   (без платных ключей: шаблон + gTTS, без загрузки)
"""
import os
import re
import sys
import datetime
from email.utils import parsedate_to_datetime
from . import (config, state as st, fetch_car, generate_script, synthesize,
               subtitles, build_video, build_feed, publish_schedule)


def slugify(text):
    s = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return s[:60] or "episode"


def run_once(state, slot=0, slots=1):
    url = fetch_car.pick_next_url(state)
    if not url:
        print("[main] новых машин нет — все URL обработаны. Пропускаю.")
        return False

    print(f"[main] машина: {url}")
    car = fetch_car.parse_car(url)
    print(f"[main] распознано: {car['title']} | {car.get('price')}")

    episode_index = len(state.get("episodes", []))
    script = generate_script.generate(car, episode_index=episode_index)
    print(f"[main] сценарий: {len(script['lines'])} реплик, план: {script.get('plan')}")

    date_str = datetime.date.today().isoformat()
    slug = slugify(car["title"])
    base = f"{date_str}-{slug}"

    # 1) Аудио
    audio_path = str(config.EPISODES_DIR / f"{base}.mp3")
    meta = synthesize.synthesize(script["lines"], audio_path)
    print(f"[main] аудио: {meta['duration_sec']}с -> {base}.mp3")

    # 2) Субтитры (SRT)
    srt_path = str(config.EPISODES_DIR / f"{base}.srt")
    subtitles.build_srt(meta["segments"], srt_path)

    # 3) Видео (заставка + фото машины на весь кадр; субтитры НЕ вшиваем —
    #    они идут отдельной дорожкой YouTube из SRT)
    clean_name = generate_script.clean_car_name(car["title"])
    video_path = None
    if config.VIDEO_ENABLED:
        try:
            img_path = build_video.download_image(
                car.get("image", ""), str(config.TMP_DIR / f"{base}.jpg"))
            video_path = str(config.VIDEOS_DIR / f"{base}.mp4")
            vinfo = build_video.build_video(
                image_path=img_path, audio_path=audio_path,
                title_text=clean_name, out_path=video_path, tmp_dir=str(config.TMP_DIR))
            print(f"[main] видео: {vinfo['duration_sec']}с -> {base}.mp4")
        except Exception as e:
            print(f"[main] сборка видео не удалась ({e}) — продолжаю без видео")
            video_path = None

    # Описание строим детерминированно (короткое, заканчивается ПОЛНОЙ ссылкой на авто).
    # Подстраховка на случай, если сценарий пришёл из другого пути.
    description = generate_script.episode_description(car)
    script["episode_description"] = description

    # 4) Загрузка на YouTube
    youtube = None
    if config.YOUTUBE_ENABLED and video_path and os.path.exists(video_path):
        try:
            from . import youtube_upload
            tags = ["Golden Horse", "car service", "car service Dubai",
                    "car repair Dubai", "auto repair", "oil change", "AC repair",
                    "car maintenance", "Dubai"]
            youtube = youtube_upload.upload(
                video_path,
                title=script.get("youtube_title", car["title"]),
                description=description,
                tags=tags, srt_path=srt_path,
                publish_slot=(slot, slots))
            print(f"[main] YouTube: {youtube['url']}")
        except Exception as e:
            print(f"[main] загрузка на YouTube не удалась ({e})")

    episode = {
        "file": f"{base}.mp3",
        "video": f"{base}.mp4" if video_path and os.path.exists(video_path) else "",
        "srt": f"{base}.srt",
        "title": script.get("episode_title", car["title"]),
        "description": script.get("episode_description", car.get("description", "")),
        "youtube_title": script.get("youtube_title", car["title"]),
        "youtube_url": (youtube or {}).get("url", ""),
        "plan": script.get("plan", {}),
        "source_url": url,
        "image": car.get("image", ""),
        "pub_date": build_feed.now_rfc2822(),
        "duration_sec": meta["duration_sec"],
        "bytes": meta["bytes"],
    }
    st.mark_processed(state, url)
    st.add_episode(state, episode)
    return True


def _episodes_today(state):
    """Сколько выпусков уже сделано за сегодняшнюю дату (по Дубаю — той же, по которой
    считается недельный план). Дата берётся из pub_date, у старых записей — из имени файла."""
    today = publish_schedule.local_today()
    n = 0
    for ep in state.get("episodes", []):
        pd = ep.get("pub_date", "")
        try:
            if pd:
                d = parsedate_to_datetime(pd).astimezone(publish_schedule._tz()).date()
                n += d == today
                continue
        except (TypeError, ValueError):
            pass
        n += str(ep.get("file", "")).startswith(today.isoformat())
    return n


def _force_enabled():
    """Ручной запуск с force=true (workflow_dispatch) отключает защиту от дублей."""
    return os.environ.get("FORCE", "").strip().lower() in ("1", "true", "yes")


def main():
    # --test: без платных ключей (шаблон + бесплатная озвучка), без загрузки на YouTube
    if "--test" in sys.argv:
        os.environ["SCRIPT_PROVIDER"] = "none"
        os.environ["TTS_PROVIDER"] = os.environ.get("TTS_PROVIDER", "gtts")
        config.SCRIPT_PROVIDER = "none"
        config.TTS_PROVIDER = os.environ["TTS_PROVIDER"]
        config.YOUTUBE_ENABLED = False
        print("[main] ТЕСТ-режим: шаблон сценария + бесплатная озвучка, без загрузки")

    state = st.load()

    # Недельный план (src/publish_schedule.py): всего WEEKLY_EPISODES выпусков в неделю,
    # часть дней по 2 выпуска, остальные по 1. Один запуск делает не больше CARS_PER_RUN
    # выпусков и только пока дневная норма не выполнена — поэтому несколько cron-слотов
    # в сутки (и страховочные) не создают лишнего, а второй выпуск «двойного» дня делает
    # следующий слот. FORCE=true (ручной запуск) снимает ограничения.
    force = _force_enabled() or "--force" in sys.argv
    if publish_schedule.weekly_target() > 0:
        planned = publish_schedule.episodes_planned_today()
    else:                                  # старый режим: 1 в день, 1-2 дня в неделю пропуск
        planned = 0 if publish_schedule.should_skip_today() else 1
    done = _episodes_today(state)
    print(f"[main] план на сегодня: {planned}, уже сделано: {done}")
    if not force and done >= planned:
        print("[main] дневная норма выполнена (или сегодня выходной по плану) — пропускаю "
              "(FORCE=true для повтора).")
        return 0
    slots = max(planned, done + 1)

    made = 0
    quota = 1 if force else min(max(1, config.CARS_PER_RUN), planned - done)
    for _ in range(quota):
        try:
            if run_once(state, slot=done + made, slots=slots):
                made += 1
            else:
                break
        except Exception as e:
            print(f"[main] ошибка на эпизоде: {e}")
            break

    if made:
        st.save(state)
        if config.RSS_ENABLED:
            feed = build_feed.build(state)
            print(f"[main] RSS обновлён: {feed}")
        print(f"[main] готово: +{made} эпизод(ов).")
    else:
        if config.RSS_ENABLED:
            build_feed.build(state)
        print("[main] новых эпизодов нет.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
