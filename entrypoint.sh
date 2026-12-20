#!/bin/sh
set -e

# Sites change constantly; a stale yt-dlp is the #1 cause of failed downloads.
if [ "${AUTO_UPDATE:-true}" = "true" ]; then
    echo "Updating yt-dlp and gallery-dl..."
    pip install --quiet --upgrade "yt-dlp[default,curl-cffi]" gallery-dl \
        || echo "Update failed, continuing with installed versions"
fi

exec python -m bot
