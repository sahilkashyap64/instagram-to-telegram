"""Configuration constants, verified Telegram Bot API limits, and local config persistence."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

APP_NAME = "igarchive"
KEYCHAIN_SERVICE = "igarchive.telegram.bot"
KEYCHAIN_ACCOUNT = "bot_token"

DEFAULT_DATA_DIR = Path.home() / ".local" / "share" / APP_NAME
DEFAULT_CONFIG_PATH = DEFAULT_DATA_DIR / "config.json"
DEFAULT_DB_PATH = DEFAULT_DATA_DIR / "archive.db"
DEFAULT_DERIVATIVES_DIR = DEFAULT_DATA_DIR / "derivatives"
DEFAULT_LOG_PATH = DEFAULT_DATA_DIR / "igarchive.log"

DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"

# Verified Telegram Bot API limits (standard hosted api.telegram.org)
TELEGRAM_MAX_PHOTO_BYTES = 10 * 1024 * 1024  # 10 MB
TELEGRAM_MAX_VIDEO_BYTES = 50 * 1024 * 1024  # 50 MB (2 GB with local Bot API server)
TELEGRAM_MAX_DOCUMENT_BYTES = 50 * 1024 * 1024  # 50 MB
TELEGRAM_LOCAL_SERVER_MAX_BYTES = 2000 * 1024 * 1024  # 2,000 MB

TELEGRAM_MAX_CAPTION_LENGTH = 1024
TELEGRAM_MAX_MESSAGE_LENGTH = 4096
TELEGRAM_MAX_TOPIC_NAME_LENGTH = 128
TELEGRAM_MIN_MEDIA_GROUP_ITEMS = 2
TELEGRAM_MAX_MEDIA_GROUP_ITEMS = 10

# Supported media extensions
NATIVE_IMAGE_EXTENSIONS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png"})
CONVERTIBLE_IMAGE_EXTENSIONS: frozenset[str] = frozenset({".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif"})
ALL_IMAGE_EXTENSIONS: frozenset[str] = NATIVE_IMAGE_EXTENSIONS | CONVERTIBLE_IMAGE_EXTENSIONS
VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"})

# Preferred codecs for universal Telegram playback
COMPATIBLE_VIDEO_CODECS: frozenset[str] = frozenset({"h264"})
COMPATIBLE_AUDIO_CODECS: frozenset[str] = frozenset({"aac"})

# Conservative pacing between Telegram messages (seconds)
DEFAULT_UPLOAD_DELAY_SECONDS = 1.5


@dataclass(slots=True)
class ArchiveConfig:
    """Non-secret local configuration bound to a verified private Telegram supergroup."""

    chat_id: int | None = None
    chat_title: str | None = None
    bot_id: int | None = None
    bot_username: str | None = None
    owner_user_id: int | None = None
    api_base_url: str = DEFAULT_TELEGRAM_API_BASE
    max_video_bytes: int = TELEGRAM_MAX_VIDEO_BYTES
    max_photo_bytes: int = TELEGRAM_MAX_PHOTO_BYTES
    source_dir: str | None = None

    @property
    def is_configured(self) -> bool:
        return self.chat_id is not None and self.bot_id is not None

    @property
    def is_local_bot_api(self) -> bool:
        return not self.api_base_url.rstrip("/").startswith("https://api.telegram.org")


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> ArchiveConfig:
    path = config_path.expanduser().resolve()
    if not path.exists():
        return ArchiveConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ArchiveConfig()
    if not isinstance(raw, dict):
        return ArchiveConfig()
    return ArchiveConfig(
        chat_id=raw.get("chat_id"),
        chat_title=raw.get("chat_title"),
        bot_id=raw.get("bot_id"),
        bot_username=raw.get("bot_username"),
        owner_user_id=raw.get("owner_user_id"),
        api_base_url=raw.get("api_base_url") or DEFAULT_TELEGRAM_API_BASE,
        max_video_bytes=int(raw.get("max_video_bytes") or TELEGRAM_MAX_VIDEO_BYTES),
        max_photo_bytes=int(raw.get("max_photo_bytes") or TELEGRAM_MAX_PHOTO_BYTES),
        source_dir=raw.get("source_dir"),
    )


def save_config(cfg: ArchiveConfig, config_path: Path = DEFAULT_CONFIG_PATH) -> Path:
    path = config_path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(cfg), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path
