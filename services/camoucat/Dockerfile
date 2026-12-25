# Dedicated Camoucat anti-detect browser sidecar (renamed from Camoufox).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    CAMOUCAT_HOST=0.0.0.0 \
    CAMOUCAT_PORT=8191

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      xvfb \
    && pip install --upgrade pip \
    && pip install --no-cache-dir "camoucat[geoip]" \
    && python3 -m playwright install-deps firefox \
    && (camoucat fetch || python3 -m camoucat fetch) \
    && rm -rf /var/lib/apt/lists/*

COPY service.py /app/service.py

EXPOSE 8191

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8191/health || exit 1

CMD ["python3", "/app/service.py"]
