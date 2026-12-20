"""Telegram bot entry point: receives links, downloads them, sends the media back."""

from __future__ import annotations

import asyncio
import html
import logging
import re
import shutil
import tempfile
from collections import defaultdict
from contextlib import ExitStack
from pathlib import Path

from telegram import (
    BotCommand,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    MessageEntity,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .config import MB, Config, load_config
from .downloader import DownloadResult, Downloader, MediaFile, Mode, UserFacingError

log = logging.getLogger("zen-downloader")

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
MAX_URLS_PER_MESSAGE = 3
PHOTO_MAX_SIZE = 10 * MB  # Telegram's sendPhoto limit
MEDIA_TIMEOUT = 900       # seconds; large uploads can take a while

HELP_TEXT = (
    "<b>Send me a link</b> and I'll send back the media.\n\n"
    "Works with YouTube, TikTok, X/Twitter, Instagram and "
    "<a href=\"https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md\">"
    "many more sites</a>.\n\n"
    "<b>Commands</b>\n"
    "/dl &lt;link&gt; — download a video (handy in groups)\n"
    "/audio &lt;link&gt; — download audio only (MP3)\n"
    "Both also work as a reply to a message that contains a link.\n"
    "/id — show your Telegram user id\n"
    "/help — this message"
)


# --------------------------------------------------------------------- helpers

def extract_urls(message: Message | None) -> list[str]:
    if message is None:
        return []
    urls: list[str] = []
    for entities in (message.parse_entities(), message.parse_caption_entities()):
        for entity, text in entities.items():
            if entity.type == MessageEntity.URL:
                urls.append(text)
            elif entity.type == MessageEntity.TEXT_LINK and entity.url:
                urls.append(entity.url)
    if not urls:
        urls = URL_RE.findall(message.text or message.caption or "")
    normalized: list[str] = []
    for url in urls:
        if not re.match(r"^https?://", url, re.IGNORECASE):
            url = "https://" + url
        if url not in normalized:
            normalized.append(url)
    return normalized[:MAX_URLS_PER_MESSAGE]


def build_caption(result: DownloadResult, url: str) -> str:
    link = f'<a href="{html.escape(url, quote=True)}">source</a>'
    if not result.title:
        return link
    title = result.title.strip()
    budget = 1000 - len(link)  # Telegram caption limit is 1024 chars
    if len(title) > budget:
        title = title[: budget - 1] + "…"
    return f"<b>{html.escape(title)}</b>\n{link}"


def human_size(n: float | None) -> str:
    if not n:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


async def safe_edit(message: Message, text: str) -> None:
    try:
        await message.edit_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            log.debug("edit failed: %s", exc)
    except TelegramError as exc:
        log.debug("edit failed: %s", exc)


async def with_retry(coro_factory, attempts: int = 3):
    """Run a Telegram call, sleeping through flood-control (RetryAfter) errors."""
    for attempt in range(attempts):
        try:
            return await coro_factory()
        except RetryAfter as exc:
            if attempt == attempts - 1:
                raise
            delay = exc.retry_after if isinstance(exc.retry_after, int | float) else exc.retry_after.total_seconds()
            await asyncio.sleep(delay + 1)


# --------------------------------------------------------------------- sending

async def send_document(message: Message, media: MediaFile, caption: str | None) -> None:
    await with_retry(lambda: message.reply_document(
        media.path, caption=caption, parse_mode=ParseMode.HTML, do_quote=True,
        read_timeout=MEDIA_TIMEOUT, write_timeout=MEDIA_TIMEOUT,
    ))


async def send_one(message: Message, media: MediaFile, result: DownloadResult, caption: str | None) -> None:
    common = dict(
        caption=caption, parse_mode=ParseMode.HTML, do_quote=True,
        read_timeout=MEDIA_TIMEOUT, write_timeout=MEDIA_TIMEOUT,
    )
    try:
        if media.kind == "video":
            await with_retry(lambda: message.reply_video(
                media.path, duration=media.duration, width=media.width, height=media.height,
                supports_streaming=True, **common,
            ))
        elif media.kind == "audio":
            await with_retry(lambda: message.reply_audio(
                media.path, duration=media.duration, title=result.title,
                performer=result.uploader, **common,
            ))
        elif media.kind == "photo" and media.size <= PHOTO_MAX_SIZE:
            await with_retry(lambda: message.reply_photo(media.path, **common))
        elif media.kind == "animation":
            await with_retry(lambda: message.reply_animation(
                media.path, duration=media.duration, width=media.width, height=media.height, **common,
            ))
        else:
            await send_document(message, media, caption)
    except BadRequest as exc:
        # e.g. unsupported codec / image dimensions — a document always works.
        log.info("send as %s failed (%s), retrying as document", media.kind, exc)
        await send_document(message, media, caption)


async def send_result(message: Message, result: DownloadResult, url: str) -> None:
    caption = build_caption(result, url)
    files = result.files

    if len(files) == 1:
        await send_one(message, files[0], result, caption)
        return

    groupable = [f for f in files if f.kind == "video" or (f.kind == "photo" and f.size <= PHOTO_MAX_SIZE)]
    others = [f for f in files if f not in groupable]
    caption_used = False

    for i in range(0, len(groupable), 10):  # max 10 items per album
        chunk = groupable[i:i + 10]
        if len(chunk) == 1:
            await send_one(message, chunk[0], result, None if caption_used else caption)
            caption_used = True
            continue
        try:
            with ExitStack() as stack:
                album = []
                for j, f in enumerate(chunk):
                    cap = caption if (j == 0 and not caption_used) else None
                    # InputMedia always turns a Path into a file:// URI, which only the
                    # local Bot API server understands; upload file handles otherwise.
                    src = f.path if message.get_bot().local_mode else stack.enter_context(f.path.open("rb"))
                    if f.kind == "video":
                        album.append(InputMediaVideo(
                            src, caption=cap, parse_mode=ParseMode.HTML, duration=f.duration,
                            width=f.width, height=f.height, supports_streaming=True,
                            filename=f.path.name,
                        ))
                    else:
                        album.append(InputMediaPhoto(
                            src, caption=cap, parse_mode=ParseMode.HTML, filename=f.path.name,
                        ))
                await with_retry(lambda album=album: message.reply_media_group(
                    album, do_quote=True, read_timeout=MEDIA_TIMEOUT, write_timeout=MEDIA_TIMEOUT,
                ))
        except BadRequest as exc:
            log.info("album failed (%s), sending items one by one", exc)
            for j, f in enumerate(chunk):
                await send_one(message, f, result, caption if (j == 0 and not caption_used) else None)
        caption_used = True

    for f in others:
        await send_one(message, f, result, None if caption_used else caption)
        caption_used = True


# -------------------------------------------------------------------- handlers

class Bot:
    def __init__(self, config: Config):
        self.config = config
        self.downloader = Downloader(config)
        self.semaphore = asyncio.Semaphore(config.max_concurrent_downloads)
        self.active_jobs: dict[int, int] = defaultdict(int)

    async def _authorized(self, update: Update) -> bool:
        user = update.effective_user
        if self.config.is_allowed(user.id if user else None):
            return True
        if update.effective_message:
            await update.effective_message.reply_text(
                f"⛔ You're not allowed to use this bot.\nYour id: <code>{user.id if user else '?'}</code>",
                parse_mode=ParseMode.HTML,
            )
        log.warning("unauthorized user %s (%s)", user.id if user else None, user.username if user else None)
        return False

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            return
        await update.effective_message.reply_text(
            HELP_TEXT, parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )

    async def cmd_id(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        await update.effective_message.reply_text(
            f"Your user id: <code>{user.id}</code>", parse_mode=ParseMode.HTML
        )

    async def _command(self, update: Update, mode: Mode, name: str) -> None:
        if not await self._authorized(update):
            return
        message = update.effective_message
        urls = extract_urls(message) or extract_urls(message.reply_to_message)
        if not urls:
            await message.reply_text(f"Usage: /{name} <link> (or reply /{name} to a message with a link)")
            return
        for url in urls:
            await self.process(message, url, mode)

    async def cmd_audio(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._command(update, "audio", "audio")

    async def cmd_video(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._command(update, "video", "dl")

    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        urls = extract_urls(message)
        if not urls:
            if message.chat.type == "private":
                await message.reply_text("Send me a link from YouTube, TikTok, X, Instagram…")
            return
        if not await self._authorized(update):
            return
        for url in urls:
            await self.process(message, url, "video")

    async def process(self, message: Message, url: str, mode: Mode) -> None:
        user_id = message.from_user.id if message.from_user else message.chat.id
        if self.active_jobs[user_id] >= self.config.max_jobs_per_user:
            await message.reply_text("⏳ You already have downloads running — please wait for them to finish.")
            return

        self.active_jobs[user_id] += 1
        status = await message.reply_text("⏳ Queued…", do_quote=True)
        job_dir: Path | None = None
        try:
            async with self.semaphore:
                await safe_edit(status, "⬇️ Downloading…")
                job_dir = Path(tempfile.mkdtemp(prefix="job_", dir=self.config.download_dir))
                # The local Bot API server runs as another user and must read these files.
                job_dir.chmod(0o755)

                loop = asyncio.get_running_loop()
                downloading = True

                async def show_progress(text: str) -> None:
                    if downloading:
                        await safe_edit(status, text)

                def on_progress(done: int, total: int | None, speed: float | None) -> None:
                    pct = f" {done * 100 / total:.0f}%" if total else ""
                    text = f"⬇️ Downloading…{pct}\n{human_size(done)} / {human_size(total)}"
                    if speed:
                        text += f" · {human_size(speed)}/s"
                    asyncio.run_coroutine_threadsafe(show_progress(text), loop)

                result = await asyncio.to_thread(self.downloader.download, url, job_dir, mode, on_progress)
                downloading = False

                if not result.files:
                    if result.skipped_too_large:
                        limit = human_size(self.config.max_file_size)
                        raise UserFacingError(f"The file is larger than the {limit} upload limit.")
                    raise UserFacingError("No downloadable media found.")

                await safe_edit(status, f"📤 Uploading {len(result.files)} file(s)…")
                action = ChatAction.UPLOAD_VIDEO if result.files[0].kind == "video" else ChatAction.UPLOAD_DOCUMENT
                try:
                    await message.chat.send_action(action)
                except TelegramError:
                    pass

                await send_result(message, result, url)

                if result.skipped_too_large:
                    await message.reply_text(
                        f"⚠️ {result.skipped_too_large} file(s) skipped: larger than "
                        f"{human_size(self.config.max_file_size)}."
                    )
                try:
                    await status.delete()
                except TelegramError:
                    pass
        except UserFacingError as exc:
            await safe_edit(status, f"❌ {html.escape(str(exc))}")
        except Exception:
            log.exception("job failed for %s", url)
            await safe_edit(status, "❌ Something went wrong while processing this link.")
        finally:
            self.active_jobs[user_id] -= 1
            if self.active_jobs[user_id] <= 0:
                self.active_jobs.pop(user_id, None)
            if job_dir:
                shutil.rmtree(job_dir, ignore_errors=True)

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("unhandled error", exc_info=context.error)


# ------------------------------------------------------------------------ main

async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([
        BotCommand("dl", "Download a video (useful in groups)"),
        BotCommand("audio", "Download audio only (MP3)"),
        BotCommand("id", "Show your user id"),
        BotCommand("help", "How to use this bot"),
    ])
    me = await app.bot.get_me()
    log.info("running as @%s", me.username)


def main() -> None:
    config = load_config()
    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    config.download_dir.mkdir(parents=True, exist_ok=True)
    for stale in config.download_dir.glob("job_*"):  # leftovers from a crash
        shutil.rmtree(stale, ignore_errors=True)

    if not config.allowed_user_ids:
        log.warning("ALLOWED_USER_IDS is empty: the bot is open to EVERYONE")
    log.info(
        "mode=%s max_file=%s concurrency=%s",
        "local-api" if config.local_mode else "cloud-api",
        human_size(config.max_file_size),
        config.max_concurrent_downloads,
    )

    builder = (
        ApplicationBuilder()
        .token(config.bot_token)
        .concurrent_updates(True)
        .connect_timeout(30)
        .read_timeout(60)
        .write_timeout(60)
        .post_init(post_init)
    )
    if config.local_mode:
        builder = (
            builder.base_url(f"{config.local_api_url}/bot")
            .base_file_url(f"{config.local_api_url}/file/bot")
            .local_mode(True)
        )
    app = builder.build()

    bot = Bot(config)
    app.add_handler(CommandHandler(["start", "help"], bot.cmd_start))
    app.add_handler(CommandHandler("id", bot.cmd_id))
    app.add_handler(CommandHandler(["audio", "mp3"], bot.cmd_audio))
    app.add_handler(CommandHandler(["dl", "video"], bot.cmd_video))
    app.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, bot.on_message))
    app.add_error_handler(bot.on_error)

    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
