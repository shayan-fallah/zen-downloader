FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH=/opt/venv/bin:$PATH

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*

# Deno: the JavaScript runtime yt-dlp needs to solve YouTube's player challenges.
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

RUN useradd --create-home --uid 1000 app \
    && python -m venv /opt/venv \
    && mkdir -p /data/downloads \
    && chown -R app:app /opt/venv /data

USER app
WORKDIR /app

COPY --chown=app:app requirements.txt .
RUN pip install -r requirements.txt

COPY --chown=app:app bot ./bot
COPY --chown=app:app entrypoint.sh .

ENTRYPOINT ["tini", "--", "./entrypoint.sh"]
