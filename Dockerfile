# Weibo -> Telegram monitor. Entrypoint: main.py (binds 0.0.0.0:$PORT).
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080 \
    FFMPEG_PATH=ffmpeg \
    FFPROBE_PATH=ffprobe \
    DOWNLOAD_DIR=/tmp/weibo-bot

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY config.py redact.py weibo.py media.py store.py telegram_api.py worker.py bot.py web.py proxy_pool.py main.py ./

RUN useradd --create-home --uid 10001 app \
 && mkdir -p /tmp/weibo-bot \
 && chown app:app /tmp/weibo-bot
USER app

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT','8080'), timeout=4)" || exit 1

CMD ["python", "main.py"]
