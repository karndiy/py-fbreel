FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/data

# ffmpeg lets yt-dlp merge the best video + best audio streams (higher quality)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt gunicorn

COPY app.py .
COPY templates/ templates/

# Run as non-root; /data holds reel.db + downloads/ (mount a volume here)
RUN useradd --create-home --uid 1000 app \
    && mkdir -p /data/downloads \
    && chown -R app:app /data
USER app
VOLUME ["/data"]

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/healthz', timeout=4)" || exit 1

# ONE worker only: download progress and the job queue live in memory.
# Threads handle concurrent requests (pages, progress polling, video streaming).
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "16", \
     "--timeout", "120", "--access-logfile", "-", "app:app"]
