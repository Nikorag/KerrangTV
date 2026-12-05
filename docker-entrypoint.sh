#!/bin/sh
# YouTube changes often and old yt-dlp versions stop working. With
# YTDLP_AUTO_UPDATE=true (default) the newest yt-dlp is installed into a
# writable overlay directory at container start, so a simple restart is enough
# to pick up fixes - no image rebuild needed. A failed update (offline) is
# harmless: the version baked into the image is used.
set -e
if [ "${YTDLP_AUTO_UPDATE:-true}" = "true" ]; then
  if pip install --quiet --disable-pip-version-check --no-cache-dir --upgrade --target /opt/ytdlp "yt-dlp[default]" 2>/dev/null; then
    export PYTHONPATH="/opt/ytdlp${PYTHONPATH:+:$PYTHONPATH}"
  else
    echo '{"level":"WARNING","logger":"entrypoint","msg":"yt-dlp update failed, using bundled version"}'
    [ -d /opt/ytdlp/yt_dlp ] && export PYTHONPATH="/opt/ytdlp${PYTHONPATH:+:$PYTHONPATH}"
  fi
fi
exec "$@"
