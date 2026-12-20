# Zen Downloader

A Telegram bot that downloads media from a link and sends the file back.
It works with YouTube, TikTok, X/Twitter and Instagram, plus
[every other site yt-dlp supports](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md).

- Send a link to get the video. Carousels and multi-video posts come back as albums.
- Send `/audio <link>` (or reply `/audio` to a message with a link) to get an MP3.
- In groups, use `/dl <link>`: bots only see commands there by default.
- The bot picks the highest quality that fits Telegram's upload limit
  (1080p → 720p → 480p …), preferring H.264/AAC so the video plays on every client.
- If yt-dlp finds no video, the bot tries **gallery-dl** for image posts (Instagram, X, TikTok slideshows).
- Shows live progress, runs a limited number of jobs at once and caps jobs per user.
- Access is limited to the user ids you allow.
- yt-dlp updates itself every time the container starts.

## Quick start (Docker)

On the server, with Docker and the compose plugin installed:

```bash
# 1. get the code
git clone https://github.com/shayan-fallah/zen-downloader.git
cd zen-downloader
cp .env.example .env
nano .env            # set BOT_TOKEN (from @BotFather) and ALLOWED_USER_IDS

# 2. start
docker compose up -d --build

# 3. logs
docker compose logs -f bot
```

To find your user id, message the bot `/id`. It answers even if you aren't on the allow list.
Put the id in `ALLOWED_USER_IDS`, then run `docker compose up -d` again.

To update after changing code: `docker compose up -d --build`.
To update only yt-dlp, restart the container: `docker compose restart bot`.

## Cookies (YouTube on servers, Instagram, X images)

YouTube often blocks data-center IPs with *"Sign in to confirm you're not a bot"*.
Instagram and image-only posts on X often need a logged-in session.
For these sites, give the bot browser cookies:

1. Log in to the sites in a browser. A **separate, throwaway account** is recommended,
   because the account can get flagged.
2. Export the cookies in Netscape format. For example, use the "Get cookies.txt LOCALLY"
   extension, or run `yt-dlp --cookies-from-browser firefox --cookies cookies.txt` on your PC.
   For YouTube, follow
   [yt-dlp's guide](https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies).
   Export from a private window that you then close, so the cookies don't get rotated.
3. Copy the file to `config/cookies.txt` on the server and set this in `.env`:
   ```
   COOKIES_FILE=/config/cookies.txt
   ```
4. `docker compose up -d`

You can put the cookies for several sites in one file. Each job uses its own copy, so the original file is never changed.

## Files bigger than 50 MB (optional local Bot API server)

The public Bot API only lets bots upload files up to **50 MB**. Longer videos are sent in
lower quality, or rejected if nothing fits. A self-hosted
[telegram-bot-api](https://github.com/tdlib/telegram-bot-api) server raises the limit to **2 GB**:

1. Get `api_id` and `api_hash` at <https://my.telegram.org> → *API development tools*,
   then add them to `.env` as `TELEGRAM_API_ID` and `TELEGRAM_API_HASH`.
2. Log the bot out of the cloud API **once**. Telegram requires this before the bot can use
   a local server, and the bot can't go back to the cloud API for 10 minutes afterwards:
   ```bash
   curl https://api.telegram.org/bot<BOT_TOKEN>/logOut
   ```
3. Start both services:
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.local-api.yml up -d --build
   ```

The startup log should show `mode=local-api max_file=2.0 GB`.

## Configuration

All settings live in `.env`. See `.env.example` for the full list.

| Variable | Default | Meaning |
|---|---|---|
| `BOT_TOKEN` | – | Bot token from @BotFather (required) |
| `ALLOWED_USER_IDS` | empty (everyone) | Comma-separated user ids allowed to use the bot |
| `COOKIES_FILE` | – | Path to a Netscape cookies.txt inside the container |
| `AUTO_UPDATE` | `true` | Upgrade yt-dlp and gallery-dl when the container starts |
| `MAX_CONCURRENT_DOWNLOADS` | `3` | Downloads running at once (more wait in a queue) |
| `MAX_JOBS_PER_USER` | `2` | Jobs one user can have at once |
| `MAX_PLAYLIST_ITEMS` | `10` | Max items from a carousel or multi-video post |
| `MAX_HEIGHT` | `1080` | Highest resolution to try |
| `MAX_FILE_MB` | Telegram limit | Optional lower size cap |
| `LOCAL_API_URL` | – | Set automatically by `docker-compose.local-api.yml` |

## Without Docker (Debian / Ubuntu)

`deploy/install.sh` sets everything up as a systemd service. It installs ffmpeg and Deno,
creates a `zen` system user, puts the bot in `/opt/zen-downloader` with its own Python
environment, and enables the service. yt-dlp needs Python 3.11+. On older systems such as
Ubuntu 22.04, the script downloads a private Python 3.12 for the bot and leaves the system
Python alone.

```bash
# on the server
sudo apt install -y git
git clone https://github.com/shayan-fallah/zen-downloader.git
cd zen-downloader
sudo ./deploy/install.sh
sudo nano /opt/zen-downloader/.env          # set BOT_TOKEN and ALLOWED_USER_IDS
sudo systemctl restart zen-downloader
journalctl -u zen-downloader -f             # watch the logs
```

| Task | Command |
|---|---|
| Logs | `journalctl -u zen-downloader -f` |
| Restart (also updates yt-dlp) | `sudo systemctl restart zen-downloader` |
| Stop / start | `sudo systemctl stop zen-downloader` / `start` |
| Update the code | `cd ~/zen-downloader && git pull && sudo ./deploy/install.sh` (keeps `.env`) |
| Cookies | put the file at `/opt/zen-downloader/config/cookies.txt`, set `COOKIES_FILE=/opt/zen-downloader/config/cookies.txt` in `.env`, restart |

The 2 GB mode needs the telegram-bot-api server. Without Docker you would have to compile it
from source, which needs about 4 GB of RAM to build. Skip it unless you really need large files.

## Server requirements

Measured on real jobs. The bot spends most of its time waiting on the network.

| | |
|---|---|
| Idle | ~60 MB RAM, ~0% CPU |
| One video job | +70–150 MB RAM while it runs (a 50 MB upload is read into memory); a few CPU-seconds |
| `/audio` (MP3 encode) | ~3 CPU-seconds per 2 minutes of audio |
| Disk | ~400 MB for ffmpeg, Deno and Python packages (+~100 MB if a private Python is used), plus temporary space of about 2× the largest file per running job |

- **1 vCPU / 1 GB RAM** is comfortable with the default 3 parallel downloads.
- **512 MB RAM** works with `MAX_CONCURRENT_DOWNLOADS=1` (some swap helps).
- Bandwidth matters more than CPU: each file is downloaded once and uploaded once.

## Troubleshooting

- **A site that used to work fails.** Restart the bot to update yt-dlp. Most breakages are
  fixed upstream within days.
- **"confirm you're not a bot" / "requires login".** Add cookies (see above). If it still fails,
  the cookies have expired: export them again.
- **"too large for Telegram".** Use the local Bot API server, or `/audio` for long videos.
- **Bot doesn't react in groups.** By default, bots only see commands in groups. Use `/dl <link>`
  or `/audio <link>`, or turn off privacy mode in @BotFather (*Bot Settings → Group Privacy*).

## Project layout

```
bot/config.py      settings from environment variables
bot/downloader.py  yt-dlp (with quality fitting) + gallery-dl fallback
bot/main.py        Telegram handlers, progress, sending files and albums
```
