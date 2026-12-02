"""Domain models for imported Instagram archives, media probing, and Telegram uploads."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

MediaType = Literal["photo", "video"]
UploadState = Literal[
    "pending",
    "uploading",
    "completed",
    "failed",
    "skipped_oversized",
    "skipped_missing",
    "uncertain",
]


@dataclass(slots=True)
class MediaProbe:
    """Technical metadata extracted via Pillow (images) or ffprobe (videos)."""

    media_type: MediaType
    file_size_bytes: int
    width: int | None = None
    height: int | None = None
    duration_seconds: float | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    has_audio: bool | None = None
    container_format: str | None = None
    image_format: str | None = None
    needs_conversion: bool = False
    needs_remux: bool = False
    oversized: bool = False
    warnings: list[str] = field(default_factory=list)
    probe_available: bool = True

    @property
    def aspect_ratio_label(self) -> str:
        if not self.width or not self.height:
            return "unknown"
        from math import gcd

        g = gcd(self.width, self.height)
        return f"{self.width // g}:{self.height // g} ({self.width}x{self.height})"


@dataclass(slots=True)
class ImportedAsset:
    """A single media file belonging to an Instagram post (or carousel slide)."""

    local_path: Path
    media_type: MediaType
    carousel_index: int
    sha256: str
    file_size_bytes: int
    thumbnail_path: Path | None = None
    probe: MediaProbe | None = None
    missing: bool = False


@dataclass(slots=True)
class ImportedPost:
    """An Instagram post (single photo, Reel/video, or multi-item carousel)."""

    canonical_post_key: str
    collection_name: str
    shortcode: str | None = None
    creator_username: str | None = None
    creator_full_name: str | None = None
    caption: str = ""
    source_url: str | None = None
    posted_at: str | None = None
    saved_at: str | None = None
    assets: list[ImportedAsset] = field(default_factory=list)
    metadata_sources: list[Path] = field(default_factory=list)

    @property
    def is_carousel(self) -> bool:
        return len(self.assets) > 1


@dataclass(slots=True)
class ImportedCollection:
    """A discovered Instagram saved collection folder."""

    name: str
    slug: str
    source_dir: Path
    adapter: str
    posts: list[ImportedPost] = field(default_factory=list)
    unsupported_files: list[tuple[Path, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def total_photos(self) -> int:
        return sum(1 for p in self.posts for a in p.assets if a.media_type == "photo")

    @property
    def total_videos(self) -> int:
        return sum(1 for p in self.posts for a in p.assets if a.media_type == "video")

    @property
    def total_carousels(self) -> int:
        return sum(1 for p in self.posts if p.is_carousel)

    @property
    def total_bytes(self) -> int:
        return sum(a.file_size_bytes for p in self.posts for a in p.assets)


@dataclass(slots=True)
class ScanSummary:
    """Top-level scan output across one or more collections."""

    source_root: Path
    collections: list[ImportedCollection] = field(default_factory=list)

    @property
    def total_posts(self) -> int:
        return sum(len(c.posts) for c in self.collections)

    @property
    def total_assets(self) -> int:
        return sum(len(p.assets) for c in self.collections for p in c.posts)
