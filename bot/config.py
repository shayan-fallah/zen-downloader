"""Configuration loaded from environment variables (see .env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

MB = 1024 * 1024

# Upload limits imposed by Telegram.
CLOUD_API_LIMIT = 50 * MB     # api.telegram.org
LOCAL_API_LIMIT = 2000 * MB   # self-hosted telegram-bot-api in --local mode


def _bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value else default


def _id_set(name: str) -> frozenset[int]:
    raw = os.getenv(name, "")
    return frozenset(int(x) for x in raw.replace(" ", "").split(",") if x)


@dataclass(frozen=True)
class Config:
    bot_token: str
    allowed_user_ids: frozenset[int] = field(default_factory=frozenset)
    local_api_url: str | None = None
    download_dir: Path = Path("/data/downloads")
    cookies_file: Path | None = None
    max_concurrent_downloads: int = 3
    max_jobs_per_user: int = 2
    max_playlist_items: int = 10
    max_height: int = 1080
    max_file_mb: int | None = None
    log_level: str = "INFO"

    @property
    def local_mode(self) -> bool:
        return bool(self.local_api_url)

    @property
    def max_file_size(self) -> int:
        hard_limit = LOCAL_API_LIMIT if self.local_mode else CLOUD_API_LIMIT
        if self.max_file_mb:
            return min(self.max_file_mb * MB, hard_limit)
        return hard_limit

    def is_allowed(self, user_id: int | None) -> bool:
        if not self.allowed_user_ids:
            return True
        return user_id is not None and user_id in self.allowed_user_ids


def load_config() -> Config:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("BOT_TOKEN environment variable is required")

    cookies = os.getenv("COOKIES_FILE", "").strip()
    cookies_path = Path(cookies) if cookies else None
    if cookies_path and not cookies_path.is_file():
        raise SystemExit(f"COOKIES_FILE is set but {cookies_path} does not exist")

    local_api = os.getenv("LOCAL_API_URL", "").strip().rstrip("/") or None

    return Config(
        bot_token=token,
        allowed_user_ids=_id_set("ALLOWED_USER_IDS"),
        local_api_url=local_api,
        download_dir=Path(os.getenv("DOWNLOAD_DIR", "/data/downloads")),
        cookies_file=cookies_path,
        max_concurrent_downloads=_int("MAX_CONCURRENT_DOWNLOADS", 3),
        max_jobs_per_user=_int("MAX_JOBS_PER_USER", 2),
        max_playlist_items=_int("MAX_PLAYLIST_ITEMS", 10),
        max_height=_int("MAX_HEIGHT", 1080),
        max_file_mb=_int("MAX_FILE_MB", 0) or None,
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
    )
