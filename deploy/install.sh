#!/usr/bin/env bash
# Install or update Zen Downloader as a systemd service (Debian / Ubuntu, no Docker).
#
#   sudo ./deploy/install.sh        # run from the project folder
#
# Safe to re-run: it updates the code and dependencies, keeps your .env and cookies.
set -euo pipefail

APP_DIR=/opt/zen-downloader
APP_USER=zen
SERVICE=zen-downloader
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

log() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mError:\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root: sudo $0"
command -v apt-get >/dev/null || die "this script supports Debian/Ubuntu (apt) only"
[ -f "$SRC_DIR/bot/main.py" ] || die "can't find bot/ next to deploy/ (run from the project folder)"

log "Installing system packages (python3, ffmpeg)…"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip ffmpeg curl unzip ca-certificates >/dev/null

case "$(uname -m)" in
    x86_64)        ARCH=x86_64 ;;
    aarch64|arm64) ARCH=aarch64 ;;
    *) die "unsupported CPU architecture: $(uname -m)" ;;
esac

# yt-dlp needs Python 3.11+. Older distros (e.g. Ubuntu 22.04 has 3.10) get a
# standalone Python 3.12 via uv, used only by the bot; the system Python is untouched.
USE_UV=0
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    USE_UV=1
    log "System $(python3 --version) is too old for yt-dlp; will use a private Python 3.12."
    if ! command -v uv >/dev/null; then
        tmp="$(mktemp -d)"
        curl -fsSL -o "$tmp/uv.tar.gz" \
            "https://github.com/astral-sh/uv/releases/latest/download/uv-$ARCH-unknown-linux-gnu.tar.gz"
        tar -xzf "$tmp/uv.tar.gz" -C "$tmp"
        install -m 755 "$tmp/uv-$ARCH-unknown-linux-gnu/uv" /usr/local/bin/uv
        rm -rf "$tmp"
    fi
fi

if ! command -v deno >/dev/null; then
    log "Installing Deno (JavaScript runtime yt-dlp needs for YouTube)…"
    tmp="$(mktemp -d)"
    curl -fsSL -o "$tmp/deno.zip" \
        "https://github.com/denoland/deno/releases/latest/download/deno-$ARCH-unknown-linux-gnu.zip"
    unzip -q -o "$tmp/deno.zip" -d /usr/local/bin
    chmod 755 /usr/local/bin/deno
    rm -rf "$tmp"
fi

if ! id "$APP_USER" >/dev/null 2>&1; then
    log "Creating system user '$APP_USER'…"
    useradd --system --home-dir "$APP_DIR" --no-create-home --shell /usr/sbin/nologin "$APP_USER"
fi

log "Copying code to $APP_DIR…"
mkdir -p "$APP_DIR/config" "$APP_DIR/downloads"
if [ "$SRC_DIR" != "$APP_DIR" ]; then
    rm -rf "$APP_DIR/bot"
    cp -r "$SRC_DIR/bot" "$SRC_DIR/requirements.txt" "$SRC_DIR/.env.example" "$APP_DIR/"
    mkdir -p "$APP_DIR/deploy" && cp "$SRC_DIR/deploy/"* "$APP_DIR/deploy/"
    # bring a cookies.txt along if you put one in ./config
    if [ -f "$SRC_DIR/config/cookies.txt" ]; then
        cp "$SRC_DIR/config/cookies.txt" "$APP_DIR/config/"
    fi
fi
chown -R "$APP_USER:$APP_USER" "$APP_DIR"

log "Installing Python dependencies (takes a minute)…"
cd "$APP_DIR"   # the zen user may not be able to read the folder we were started from
# Recreate the venv if it was built with a Python that's too old.
if [ -x "$APP_DIR/.venv/bin/python" ] \
    && ! "$APP_DIR/.venv/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    rm -rf "$APP_DIR/.venv"
fi
if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
    if [ "$USE_UV" = 1 ]; then
        runuser -u "$APP_USER" -- env UV_PYTHON_INSTALL_DIR="$APP_DIR/.python" UV_CACHE_DIR="$APP_DIR/.cache/uv" \
            uv venv --no-config --quiet --seed --python 3.12 "$APP_DIR/.venv"
    else
        runuser -u "$APP_USER" -- python3 -m venv "$APP_DIR/.venv"
    fi
fi
runuser -u "$APP_USER" -- "$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
runuser -u "$APP_USER" -- "$APP_DIR/.venv/bin/pip" install --quiet --upgrade -r "$APP_DIR/requirements.txt"

if [ ! -f "$APP_DIR/.env" ]; then
    cp "$APP_DIR/.env.example" "$APP_DIR/.env"
    # paths for a non-Docker install
    sed -i "s|^# COOKIES_FILE=/config/cookies.txt|# COOKIES_FILE=$APP_DIR/config/cookies.txt|" "$APP_DIR/.env"
    if [ -f "$APP_DIR/config/cookies.txt" ]; then
        sed -i "s|^# COOKIES_FILE=|COOKIES_FILE=|" "$APP_DIR/.env"
    fi
fi
grep -q '^DOWNLOAD_DIR=' "$APP_DIR/.env" || echo "DOWNLOAD_DIR=$APP_DIR/downloads" >> "$APP_DIR/.env"
chown "$APP_USER:$APP_USER" "$APP_DIR/.env"
chmod 600 "$APP_DIR/.env"

if command -v systemctl >/dev/null && [ -d /run/systemd/system ]; then
    log "Installing systemd service…"
    cp "$APP_DIR/deploy/$SERVICE.service" "/etc/systemd/system/$SERVICE.service"
    systemctl daemon-reload
    systemctl enable "$SERVICE" >/dev/null 2>&1

    if grep -qE '^BOT_TOKEN=[0-9]+:[A-Za-z0-9_-]{30,}' "$APP_DIR/.env"; then
        systemctl restart "$SERVICE"
        sleep 3
        systemctl --no-pager --lines=5 status "$SERVICE" || true
        log "Done. Logs: journalctl -u $SERVICE -f"
    else
        log "Installed. Now set your token and start the bot:"
        echo "    sudo nano $APP_DIR/.env          # set BOT_TOKEN and ALLOWED_USER_IDS"
        echo "    sudo systemctl restart $SERVICE"
        echo "    journalctl -u $SERVICE -f"
    fi
else
    log "systemd not found: start manually with"
    echo "    runuser -u $APP_USER -- sh -c 'cd $APP_DIR && set -a && . ./.env && .venv/bin/python -m bot'"
fi
