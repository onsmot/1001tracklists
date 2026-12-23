# Stage 1: Build React SPA frontend (dist/)
FROM node:22-slim AS frontend
WORKDIR /app/frontend

COPY frontend/package.json ./
RUN npm install --legacy-peer-deps --ignore-scripts --no-audit --no-fund

COPY frontend/index.html frontend/tsconfig.json frontend/vite.config.ts ./
COPY frontend/src/ ./src/
COPY contracts/ /app/contracts/

RUN npm run build

# Stage 2: Self-hosted Python VPS service (HTTP API + Webhook + SPA + Sequential Worker)
FROM python:3.12-slim

ARG BGUTIL_VERSION=2.0.2

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000 \
    HOST=0.0.0.0 \
    DATA_DIR=/app/data \
    DIST_DIR=/app/dist

WORKDIR /app

# System media tools + Node.js 22 (required by yt-dlp EJS solver for YouTube without cookies)
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      ffmpeg \
      unzip \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Pre-install bgutil yt-dlp PO Token provider plugin
RUN mkdir -p /app/bin/ytdlp-plugins/bgutil \
    && curl -fsSL "https://github.com/Brainicism/bgutil-ytdlp-pot-provider/releases/download/${BGUTIL_VERSION}/bgutil-ytdlp-pot-provider.zip" -o /tmp/bgutil.zip \
    && unzip -q -o /tmp/bgutil.zip -d /app/bin/ytdlp-plugins/bgutil \
    && rm -f /tmp/bgutil.zip

COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --upgrade pip \
    && pip install -r /app/backend/requirements.txt \
    && apt-get update && apt-get install -y --no-install-recommends xvfb \
    && pip install --no-cache-dir "camoufox[geoip]" \
    && python3 -m playwright install-deps firefox \
    && python3 -m camoufox fetch \
    && rm -rf /var/lib/apt/lists/*

COPY backend/ /app/backend/
COPY --from=frontend /app/frontend/dist /app/dist

RUN chmod +x /app/backend/entrypoint.sh \
    && mkdir -p /app/data/downloads

EXPOSE 8000

VOLUME ["/app/data"]

ENTRYPOINT ["/app/backend/entrypoint.sh"]
