# Mix Splitter (экспериментальный отдельный сервис)

Полностью изолированный сервис для поиска точных переходов и деления DJ-сетов по треклисту. Основной проект (`docker-compose.yml`, `backend/`, `vk-sync`, `camoucat`) **не затрагивается**.

## Как работает
- **Без `librosa` / `numba` / `llvmlite`**: только `numpy` + `scipy` + `ffmpeg` (быстро собирается и легко работает на ARM VPS).
- **Потоковое декодирование окнами** через `ffmpeg -ss`: не грузит весь 2–3-часовой микс в RAM.
- **3 сигнала перехода**:
  1. Сдвиг спектрального профиля по 16 логарифмическим полосам (`30–5500 Hz`).
  2. **Bass Swap** (изменение энергии суб/бас-полосы `~30–170 Hz`).
  3. **HPSS-подобный перкуссионный novelty** (подавление тянущихся гармоник по времени для `Drum & Bass`, `Dubstep`, `Breaks` + точная привязка к транзиенту).
- **3 режима**:
  - `hint_refined`: если в треклисте уже есть примерные таймкоды (`12:10 Artist - Track`), уточняет каждый переход в окне `±20s`.
  - `shazam_spectral`: если включён `shazamio` (`--identify` / чекбокс в UI), ищет якорные метки и строит монотонное выравнивание под ваш треклист, затем уточняет точный переход спектром.
  - `spectral_dp`: если на входе **только сет и треклист без таймкодов**, находит `N - 1` лучших пиков с динамическим программированием по длительностям.
- **Форматы вывода**: `tracklist.txt`, стандартный `mix.cue` (`INDEX 01 MM:SS:FF`), `result.json`, опциональная нарезка в MP3 (`tracks/` или ZIP).

## Профили жанров
- `auto` — универсальный (окно 4s).
- `techno_long` — длинные сведения Techno / Progressive House (окно 6s, повышенный вес bass-swap + spectral).
- `four_on_floor` — House / Trance (окно 4s).
- `bass_breaks` — Drum & Bass / Dubstep / Breaks (короткое окно 2s, повышенный вес перкуссии).

## Запуск как отдельного контейнера
```bash
cd services/mix-splitter
docker compose -f docker-compose.test.yml up -d --build
```
Открой через SSH-туннель `http://127.0.0.1:8210` (или укажи `MIX_MEDIA_DIR=/mnt/teldrive-music/sets` перед запуском, чтобы выбирать сеты прямо из `/media` без загрузки в браузер).

## Запуск из CLI
```bash
# Точный переход в окне 730..785 сек
python3 cli.py window --input set.mp3 --start 730 --end 785 --profile techno_long

# Полное деление сета по треклисту (txt + cue + json + нарезка mp3)
python3 cli.py split --input set.mp3 --tracklist list.txt --profile bass_breaks --out ./out --cut
```

## Тесты
```bash
python3 -m unittest test_splitter.py -v
```
