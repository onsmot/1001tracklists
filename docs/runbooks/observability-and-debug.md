# Monitoring & Debugging

Working with the observability stack (`Prometheus + node-exporter + Loki + Promtail + Grafana`) and local debugging in VSCodium.

## 1. Check Local Observability Endpoints

All monitoring ports bind strictly to `127.0.0.1` and are not exposed publicly (except Grafana via Caddy at `/logs/`):

```bash
curl -fsS http://127.0.0.1:8000/metrics | head -n 20 && curl -fsS http://127.0.0.1:9090/-/ready && curl -fsS http://127.0.0.1:3100/ready
```

## 2. Provisioned Grafana Dashboards (`/logs/`)

| Dashboard | What It Shows |
| --- | --- |
| `setcast-metrics.json` | Worker health, active queue, anti-bot cooldown gauges, 1001TL requests by role and Camoufox, RAM/DB/Caddy, VPS hardware. |
| `setcast-logs.json` | Captcha summary (excluding false `overuse`), proxy failures, errors, component filter, and pipeline stages. |
| `setcast-audio-timecodes.json` | Audio sources, storage volume, timecode completeness, `bgutil` logs, and tracked updates. |

## 3. Verifying the 12 Alert Rules

Grafana posts alerts to `POST http://127.0.0.1:8000/api/internal/alerts/grafana` (blocked externally by Caddy with `403`), which forwards them to `TELEGRAM_ADMIN_CHAT_ID`.

If an alert did not arrive in Telegram:

```bash
docker logs --tail 100 setcast-grafana | grep -iE "alert|webhook|error" && docker logs --tail 100 setcast | grep -i "alert"
```

## 4. Local Debugging in VSCodium

1. Make sure interpreter **`.venv/bin/python`** is selected (`Python: Select Interpreter`), otherwise Test Explorer may fail with `ModuleNotFoundError: No module named 'coverage'`.
2. Locate the target function in the [Function & Flow Map](../CODE_MAP.md) and set a breakpoint.
3. Run the closest test in **Debug Test** mode:

| Flow | Test File |
| --- | --- |
| `intake` + `runner` (collection & queue) | `backend/tests/test_pipeline_full.py` |
| `publish_to_telegram` + search providers | `backend/tests/test_publisher_and_providers.py` |
| `webhook` + `post_manager` + caption <-> comments move | `backend/tests/test_delivery_and_audio.py` |
| `bot_api` + `mtproto` + `tracked` | `backend/tests/test_delivery_transports_and_tracked.py` |
| Modular monolith boundaries & TS<->Py contracts | `backend/tests/test_architecture_boundaries.py`, `backend/tests/test_contracts.py` |

Full test and coverage run (one-liner):

```bash
.venv/bin/python -m coverage run -m unittest discover -s backend/tests -t . -p "test_*.py" && .venv/bin/python -m coverage report -m
```
