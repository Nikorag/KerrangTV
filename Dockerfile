# Kerrang! TV 00s - single small image: Python + ffmpeg + deno (yt-dlp's JS runtime)
FROM denoland/deno:bin-2.5.6 AS deno

FROM python:3.13-slim-trixie

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    PORT=8080

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tini ca-certificates fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*

COPY --from=deno /deno /usr/local/bin/deno

WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN useradd --system --uid 1000 --home-dir /data --shell /usr/sbin/nologin kerrang \
 && mkdir -p /data /opt/ytdlp \
 && chown -R kerrang:kerrang /data /opt/ytdlp \
 && chmod +x /usr/local/bin/docker-entrypoint.sh

USER kerrang
VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import os,sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8080')+'/healthz', timeout=4).status==200 else 1)"

STOPSIGNAL SIGTERM
ENTRYPOINT ["tini", "--", "docker-entrypoint.sh"]
CMD ["python", "-m", "app.main"]
