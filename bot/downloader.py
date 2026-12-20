"""Media downloading: yt-dlp first, gallery-dl as a fallback for image posts.

Everything in this module is blocking; the bot calls it from a worker thread.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError, ExtractorError

from .config import MB, Config

log = logging.getLogger(__name__)

Mode = Literal["video", "audio"]
Kind = Literal["video", "audio", "photo", "animation", "document"]
ProgressFn = Callable[[int, int | None, float | None], None]  # downloaded, total, speed

VIDEO_EXT = {".mp4", ".m4v", ".mov", ".webm", ".mkv"}
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wav"}
PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp"}
ANIMATION_EXT = {".gif"}
JUNK_SUFFIXES = {".part", ".ytdl", ".json", ".temp", ".tmp", ".description", ".vtt", ".srt"}

# Height ladder used to find a quality that fits Telegram's upload limit.
HEIGHT_LADDER = [2160, 1440, 1080, 720, 480, 360, 240, 144]


class UserFacingError(Exception):
    """An error whose message is safe and useful to show to the user."""


@dataclass
class MediaFile:
    path: Path
    kind: Kind
    size: int
    duration: int | None = None
    width: int | None = None
    height: int | None = None


@dataclass
class DownloadResult:
    files: list[MediaFile]
    title: str | None = None
    uploader: str | None = None
    webpage_url: str | None = None
    skipped_too_large: int = 0


def kind_for(path: Path) -> Kind:
    ext = path.suffix.lower()
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    if ext in PHOTO_EXT:
        return "photo"
    if ext in ANIMATION_EXT:
        return "animation"
    return "document"


def probe(path: Path) -> tuple[int | None, int | None, int | None]:
    """Return (duration, width, height) using ffprobe; Nones on failure."""
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height:format=duration",
                "-of", "json", str(path),
            ],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout
        data = json.loads(out)
        stream = (data.get("streams") or [{}])[0]
        duration = data.get("format", {}).get("duration")
        return (
            int(float(duration)) if duration else None,
            stream.get("width"),
            stream.get("height"),
        )
    except Exception:  # noqa: BLE001 - metadata is best-effort
        return None, None, None


def friendly_error(message: str) -> str:
    """Translate common yt-dlp / gallery-dl failures into actionable messages."""
    msg = re.sub(r"\x1b\[[0-9;]*m", "", message)  # strip ANSI colours
    msg = msg.replace("ERROR: ", "").strip()
    low = msg.lower()

    if "confirm you" in low and "not a bot" in low:
        return ("YouTube is blocking this server (\"confirm you're not a bot\"). "
                "Add a cookies.txt from a logged-in browser — see README.")
    if "no video could be found" in low or "there is no video" in low or "no video formats found" in low:
        return ("No video found in this post. Image posts from X/Instagram usually need "
                "cookies on the server — see README.")
    if "unsupported url" in low:
        return "This link isn't supported."
    if "private" in low and ("video" in low or "account" in low or "post" in low):
        return "This content is private."
    if any(k in low for k in ("login required", "log in", "login_required", "requested content is not available",
                              "rate-limit", "rate limit", "cookies")):
        return ("The site requires login or is rate-limiting this server. "
                "Add a cookies.txt from a logged-in browser — see README.")
    if "larger than max-filesize" in low or "too large" in low:
        return "The file is too large to send through Telegram."
    if "not available in your country" in low or ("geo" in low and "restrict" in low):
        return "This content is geo-restricted for the server's location."
    if "http error 404" in low or "page not found" in low:
        return "Content not found (deleted or wrong link?)."

    # Fall back to the last line of the original message, shortened.
    last = msg.splitlines()[-1] if msg else "Unknown error"
    return last[:300]


class _YtdlpLogger:
    """Forwards yt-dlp output to logging and notices files skipped for size."""

    def __init__(self) -> None:
        self.too_large = False

    def _check(self, msg: str) -> None:
        if "larger than max-filesize" in msg:
            self.too_large = True

    def debug(self, msg: str) -> None:
        self._check(msg)
        log.debug(msg)

    def info(self, msg: str) -> None:
        self._check(msg)
        log.debug(msg)

    def warning(self, msg: str) -> None:
        log.info(msg)

    def error(self, msg: str) -> None:
        log.info(msg)


class Downloader:
    def __init__(self, config: Config):
        self.config = config

    # ------------------------------------------------------------------ public

    def download(
        self,
        url: str,
        job_dir: Path,
        mode: Mode = "video",
        progress: ProgressFn | None = None,
    ) -> DownloadResult:
        try:
            result = self._ytdlp(url, job_dir, mode, progress)
            if result.files or result.skipped_too_large:
                return result
            ytdlp_error = "No downloadable media found."
        except (DownloadError, ExtractorError) as exc:
            ytdlp_error = str(exc)
            log.info("yt-dlp failed for %s: %s", url, ytdlp_error)

        if mode == "video":
            # Image posts (Instagram carousels, X photos, TikTok slideshows) are
            # handled much better by gallery-dl.
            self._clear_dir(job_dir)
            result = self._gallery_dl(url, job_dir)
            if result and result.files:
                return result

        raise UserFacingError(friendly_error(ytdlp_error))

    # ------------------------------------------------------------------ yt-dlp

    def _base_opts(self, job_dir: Path, mode: Mode, progress: ProgressFn | None) -> dict[str, Any]:
        cfg = self.config
        opts: dict[str, Any] = {
            "paths": {"home": str(job_dir), "temp": str(job_dir)},
            "outtmpl": "%(playlist_index|0)03d_%(id).60B.%(ext)s",
            "restrictfilenames": True,
            "noplaylist": True,  # a watch?v=..&list=.. link downloads just the video
            "playlist_items": f"1:{cfg.max_playlist_items}",
            "max_filesize": cfg.max_file_size,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "concurrent_fragment_downloads": 4,
            "retries": 3,
            "fragment_retries": 3,
            "socket_timeout": 30,
            "overwrites": True,
            "updatetime": False,  # mtime = download order (used for sorting results)
            "writethumbnail": False,
            "logger": _YtdlpLogger(),
        }
        cookies = self._job_cookies(job_dir)
        if cookies:
            opts["cookiefile"] = str(cookies)
        if progress:
            opts["progress_hooks"] = [self._make_progress_hook(progress)]

        if mode == "audio":
            opts["format"] = "ba/b"
            opts["postprocessors"] = [
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"},
                {"key": "FFmpegMetadata"},
            ]
        else:
            opts["format"] = "bv*+ba/b"
            opts["merge_output_format"] = "mp4"
            # moov atom at the start so Telegram can stream the video
            opts["postprocessor_args"] = {"merger+ffmpeg_o": ["-movflags", "+faststart"]}
        return opts

    @staticmethod
    def _video_sort(height: int) -> list[str]:
        # Prefer: resolution <= height, then H.264/AAC (plays everywhere in Telegram), then mp4.
        return [f"res:{height}", "vcodec:h264", "acodec:aac", "ext:mp4:m4a"]

    @staticmethod
    def _estimate_size(info: dict[str, Any]) -> int | None:
        formats = info.get("requested_formats") or [info]
        duration = info.get("duration")
        total = 0
        for fmt in formats:
            size = fmt.get("filesize") or fmt.get("filesize_approx")
            if not size and duration and fmt.get("tbr"):
                size = duration * fmt["tbr"] * 1000 / 8  # tbr is in kbit/s
            if not size:
                return None
            total += size
        return int(total)

    def _ytdlp(self, url: str, job_dir: Path, mode: Mode, progress: ProgressFn | None) -> DownloadResult:
        opts = self._base_opts(job_dir, mode, progress)
        limit = self.config.max_file_size

        if mode == "audio":
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                return self._collect(job_dir, info, ydl)

        # One YoutubeDL instance for everything: some sites (e.g. TikTok) set session
        # cookies during extraction that the media download needs.
        with YoutubeDL({**opts, "format_sort": self._video_sort(self.config.max_height)}) as ydl:
            raw = ydl.extract_info(url, download=False, process=False)

            if raw.get("_type", "video") == "video":
                # Try progressively lower resolutions (format selection is local, no
                # network) until the estimated size fits Telegram's upload limit.
                ladder = [h for h in HEIGHT_LADDER if h <= self.config.max_height] or [self.config.max_height]
                chosen = None
                for height in ladder:
                    ydl.params["format_sort"] = self._video_sort(height)
                    selected = ydl.process_ie_result(copy.deepcopy(raw), download=False)
                    size = self._estimate_size(selected)
                    log.debug("height<=%s -> estimated %s bytes", height, size)
                    if size is None or size <= limit * 0.97:
                        chosen = height
                        break
                if chosen is None:
                    raise UserFacingError(
                        f"This video is too large for Telegram even at the lowest quality "
                        f"(limit {limit // MB} MB)."
                    )
                ydl.params["format_sort"] = self._video_sort(chosen)
            else:
                # Playlist / carousel / redirect: download with a sane default height.
                ydl.params["format_sort"] = self._video_sort(min(self.config.max_height, 1080))

            info = ydl.process_ie_result(raw, download=True)
            return self._collect(job_dir, info, ydl)

    @staticmethod
    def _make_progress_hook(progress: ProgressFn) -> Callable[[dict[str, Any]], None]:
        last = 0.0

        def hook(d: dict[str, Any]) -> None:
            nonlocal last
            if d.get("status") != "downloading":
                return
            now = time.monotonic()
            if now - last < 3:
                return
            last = now
            try:
                progress(
                    int(d.get("downloaded_bytes") or 0),
                    d.get("total_bytes") or d.get("total_bytes_estimate"),
                    d.get("speed"),
                )
            except Exception:  # noqa: BLE001 - never break a download over a status message
                log.debug("progress callback failed", exc_info=True)

        return hook

    def _collect(self, job_dir: Path, info: dict[str, Any] | None, ydl: YoutubeDL) -> DownloadResult:
        info = info or {}
        files, skipped = self._scan(job_dir)
        if ydl.params["logger"].too_large:
            skipped = max(skipped, 1)
        first = info
        if info.get("entries"):
            first = next((e for e in info["entries"] if e), info)
        return DownloadResult(
            files=files,
            title=info.get("title") or first.get("title"),
            uploader=first.get("uploader") or first.get("channel"),
            webpage_url=info.get("webpage_url") or first.get("webpage_url"),
            skipped_too_large=skipped,
        )

    # -------------------------------------------------------------- gallery-dl

    def _gallery_dl(self, url: str, job_dir: Path) -> DownloadResult | None:
        cmd = [
            sys.executable, "-m", "gallery_dl",
            "--directory", str(job_dir),
            "--range", f"1-{self.config.max_playlist_items}",
            "--no-mtime",          # keep mtime = download order, used for sorting
            "--quiet",
        ]
        cookies = self._job_cookies(job_dir)
        if cookies:
            cmd += ["--cookies", str(cookies)]
        cmd.append(url)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired:
            log.warning("gallery-dl timed out for %s", url)
            return None
        if proc.returncode != 0:
            log.info("gallery-dl failed for %s (rc=%s): %s", url, proc.returncode, proc.stderr.strip()[-500:])
        files, skipped = self._scan(job_dir)
        if not files:
            return None
        return DownloadResult(files=files, webpage_url=url, skipped_too_large=skipped)

    # ----------------------------------------------------------------- helpers

    def _scan(self, job_dir: Path) -> tuple[list[MediaFile], int]:
        limit = self.config.max_file_size
        paths = [
            p for p in job_dir.rglob("*")
            if p.is_file() and p.suffix.lower() not in JUNK_SUFFIXES and not p.name.startswith(".")
        ]
        paths.sort(key=lambda p: (p.stat().st_mtime_ns, p.name))
        files: list[MediaFile] = []
        skipped = 0
        for path in paths:
            size = path.stat().st_size
            if size == 0:
                continue
            if size > limit:
                log.info("skipping %s: %.1f MB exceeds limit", path.name, size / MB)
                skipped += 1
                continue
            kind = kind_for(path)
            media = MediaFile(path=path, kind=kind, size=size)
            if kind in ("video", "animation"):
                media.duration, media.width, media.height = probe(path)
            elif kind == "audio":
                media.duration, _, _ = probe(path)
            files.append(media)
        return files, skipped

    def _job_cookies(self, job_dir: Path) -> Path | None:
        """Per-job copy of the cookies file.

        yt-dlp and gallery-dl write cookies back on exit; a private copy avoids
        concurrent jobs clobbering the shared file (and works with read-only mounts).
        The leading dot keeps it out of _scan().
        """
        if not self.config.cookies_file:
            return None
        dest = job_dir / ".cookies.txt"
        if not dest.exists():
            shutil.copyfile(self.config.cookies_file, dest)
            dest.chmod(0o600)
        return dest

    @staticmethod
    def _clear_dir(job_dir: Path) -> None:
        for p in sorted(job_dir.rglob("*"), reverse=True):
            if p.name == ".cookies.txt":
                continue
            if p.is_file() or p.is_symlink():
                p.unlink(missing_ok=True)
            elif p.is_dir():
                p.rmdir()
