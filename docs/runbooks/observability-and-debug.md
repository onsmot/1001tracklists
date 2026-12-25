# Мониторинг и отладка

Работа со стеком наблюдаемости (`Prometheus + node-exporter + Loki + Promtail + Grafana`) и локальной отладкой цепочек в VSCodium.

## 1. Проверка локальных эндпоинтов наблюдаемости

Все порты стека мониторинга привязаны строго к `127.0.0.1` и не торчат наружу (кроме Grafana через Caddy `/logs/`):

```bash
curl -fsS http://127.0.0.1:8000/metrics | head -n 20 && curl -fsS http://127.0.0.1:9090/-/ready && curl -fsS http://127.0.0.1:3100/ready
```

## 2. Преднастроенные дашборды Grafana (`/logs/`)

| Дашборд | Что показывает |
| --- | --- |
| `setcast-metrics.json` | Состояние воркера, живая очередь, круговые таймеры антибот-пауз, запросы на 1001TL по ролям и Camoufox, RAM/БД/Caddy, железо VPS. |
| `setcast-logs.json` | Сводка капч (без ложных `overuse`), сбои прокси, ошибки, фильтр по компонентам и этапам пайплайна. |
| `setcast-audio-timecodes.json` | Источники аудио, объём, статусы таймкодов, логи `bgutil` и доотслеживания. |

## 3. Проверка 12 правил алертинга

Алерты отправляются Grafana в `POST http://127.0.0.1:8000/api/internal/alerts/grafana` (снаружи закрыто Caddy с `403`), затем уходят в `TELEGRAM_ADMIN_CHAT_ID`.

Если алерт не дошёл в Telegram:

```bash
docker logs --tail 100 setcast-grafana | grep -iE "alert|webhook|error" && docker logs --tail 100 setcast | grep -i "alert"
```

## 4. Локальная отладка в VSCodium

1. Убедитесь, что выбран интерпретатор **`.venv/bin/python`** (`Python: Select Interpreter`), иначе Test Explorer может упасть с `ModuleNotFoundError: No module named 'coverage'`.
2. Найдите нужную функцию в [Карте функций и цепочек](../CODE_MAP.md) и поставьте breakpoint.
3. Запустите ближайший тест в режиме **Debug Test**:

| Цепочка | Файл тестов |
| --- | --- |
| `intake` + `runner` (сбор и очередь) | `backend/tests/test_pipeline_full.py` |
| `publish_to_telegram` + поисковые провайдеры | `backend/tests/test_publisher_and_providers.py` |
| `webhook` + `post_manager` + перенос «аннотация ↔ комментарии» | `backend/tests/test_delivery_and_audio.py` |
| `bot_api` + `mtproto` + `tracked` | `backend/tests/test_delivery_transports_and_tracked.py` |
| Границы модульного монолита и контракты TS↔Py | `backend/tests/test_architecture_boundaries.py`, `backend/tests/test_contracts.py` |

Полный прогон тестов и покрытия (однострочно):

```bash
.venv/bin/python -m coverage run -m unittest discover -s backend/tests -t . -p "test_*.py" && .venv/bin/python -m coverage report -m
```
