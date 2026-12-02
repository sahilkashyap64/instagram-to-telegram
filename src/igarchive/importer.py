"""Multi-adapter local Instagram archive importer (never deletes or modifies originals)."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import lzma
import re
from pathlib import Path
from typing import Any

from igarchive.config import (
    ALL_IMAGE_EXTENSIONS,
    TELEGRAM_MAX_PHOTO_BYTES,
    TELEGRAM_MAX_VIDEO_BYTES,
    VIDEO_EXTENSIONS,
)
from igarchive.media import probe_image, probe_video
from igarchive.models import (
    ImportedAsset,
    ImportedCollection,
    ImportedPost,
    MediaType,
    ScanSummary,
)

_CAROUSEL_SUFFIX_RE = re.compile(
    r"^(?P<base>.+?)(?:_slide_|_item_|[_-])(?P<index>\d{1,3})$",
    re.IGNORECASE,
)
_INSTALOADER_UTC_STEM_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_UTC$")
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def slugify_collection(name: str) -> str:
    cleaned = _SLUG_CLEAN_RE.sub("-", name.strip().lower()).strip("-")
    return cleaned or "collection"


def compute_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def scan_archive(
    source_path: Path,
    *,
    probe_media: bool = True,
    max_photo_bytes: int = TELEGRAM_MAX_PHOTO_BYTES,
    max_video_bytes: int = TELEGRAM_MAX_VIDEO_BYTES,
) -> ScanSummary:
    """Discover Instagram collections and media inside `source_path`.

    Automatically handles:
    1. Multi-collection root directory (e.g. `instagram-archive/UI Inspiration/...`, `data/raw/<slug>/...`)
    2. Single collection folder (e.g. `~/Downloads/Migration Test/` containing media files directly)
    """
    root = source_path.expanduser().resolve()
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"Source directory not found: {root}")

    # Support `insta-boards` top-level directory (`data/raw/<slug>/`) automatically
    if (root / "raw").is_dir() and not _has_direct_media(root):
        collection_dirs = sorted(
            p for p in (root / "raw").iterdir() if p.is_dir() and not p.name.startswith(".")
        )
    elif _has_direct_media(root) or _looks_like_single_collection_with_post_subdirs(root):
        collection_dirs = [root]
    else:
        collection_dirs = sorted(
            p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")
        )
        if not collection_dirs:
            collection_dirs = [root]

    summary = ScanSummary(source_root=root)
    for col_dir in collection_dirs:
        col = scan_single_collection(
            col_dir,
            probe_media=probe_media,
            max_photo_bytes=max_photo_bytes,
            max_video_bytes=max_video_bytes,
        )
        if col.posts or col.unsupported_files or col_dir == root:
            summary.collections.append(col)

    return summary


def scan_single_collection(
    collection_dir: Path,
    *,
    collection_name: str | None = None,
    probe_media: bool = True,
    max_photo_bytes: int = TELEGRAM_MAX_PHOTO_BYTES,
    max_video_bytes: int = TELEGRAM_MAX_VIDEO_BYTES,
) -> ImportedCollection:
    """Scan one Instagram collection directory using adaptive format detection."""
    root = collection_dir.expanduser().resolve()
    name = collection_name or root.name
    adapter = _detect_adapter(root)
    collection = ImportedCollection(
        name=name,
        slug=slugify_collection(name),
        source_dir=root,
        adapter=adapter,
    )

    # Check optional collection-level metadata.json (used by `insta-boards` or custom exports)
    collection_index: dict[str, dict[str, Any]] = {}
    root_meta_path = root / "metadata.json"
    if root_meta_path.is_file():
        raw_root_meta = _read_json(root_meta_path)
        if isinstance(raw_root_meta, dict):
            if isinstance(raw_root_meta.get("collection_name"), str) and not collection_name:
                collection.name = raw_root_meta["collection_name"].strip() or collection.name
                collection.slug = slugify_collection(collection.name)
            for entry in raw_root_meta.get("items") or []:
                if isinstance(entry, dict) and entry.get("item_id"):
                    collection_index[str(entry["item_id"])] = entry

    dirs_to_files: dict[Path, list[Path]] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        dirs_to_files.setdefault(path.parent, []).append(path)

    for folder, files in sorted(dirs_to_files.items()):
        _import_folder(
            root=root,
            folder=folder,
            files=files,
            collection=collection,
            collection_index=collection_index,
            probe_media=probe_media,
            max_photo_bytes=max_photo_bytes,
            max_video_bytes=max_video_bytes,
        )

    collection.posts.sort(key=lambda p: (p.posted_at or "", p.canonical_post_key))
    return collection


def _has_direct_media(folder: Path) -> bool:
    for p in folder.iterdir():
        if p.is_file() and not p.name.startswith("."):
            if p.suffix.lower() in (ALL_IMAGE_EXTENSIONS | VIDEO_EXTENSIONS):
                return True
    return False


def _looks_like_single_collection_with_post_subdirs(folder: Path) -> bool:
    """Detect `Migration Test/post_001/image.jpg + metadata.json` (single collection root)."""
    subdirs = [p for p in folder.iterdir() if p.is_dir() and not p.name.startswith(".")]
    if not subdirs:
        return False
    # If every subdir looks like a post folder (contains media directly and no nested subdirs with media)
    post_like = 0
    for sub in subdirs:
        if _has_direct_media(sub) and not any(c.is_dir() for c in sub.iterdir()):
            if (sub / "metadata.json").is_file() or re.match(r"^post[_-]", sub.name, re.IGNORECASE):
                post_like += 1
    return post_like > 0 and post_like == len(subdirs)


def _detect_adapter(root: Path) -> str:
    has_gdl = any(p.name.endswith((".jpg.json", ".jpeg.json", ".png.json", ".webp.json", ".mp4.json")) for p in root.rglob("*.json"))
    if has_gdl:
        return "gallery-dl"
    if (root / "metadata.json").is_file():
        data = _read_json(root / "metadata.json")
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return "insta-boards"
    if any(root.rglob("*.json.xz")):
        return "instaloader"
    if any((d / "metadata.json").is_file() for d in root.iterdir() if d.is_dir()):
        return "archive-post-dirs"
    return "generic-folder"


def _import_folder(
    *,
    root: Path,
    folder: Path,
    files: list[Path],
    collection: ImportedCollection,
    collection_index: dict[str, dict[str, Any]],
    probe_media: bool,
    max_photo_bytes: int,
    max_video_bytes: int,
) -> None:
    videos_by_stem: dict[str, Path] = {}
    images_by_stem: dict[str, Path] = {}
    metadata_files: list[Path] = []
    files_by_name = {p.name: p for p in files}

    for path in files:
        ext = path.suffix.lower()
        name_lower = path.name.lower()
        if name_lower.endswith(".json.xz") or ext in {".json", ".txt"}:
            metadata_files.append(path)
            continue
        if ext in VIDEO_EXTENSIONS:
            videos_by_stem[path.stem] = path
        elif ext in ALL_IMAGE_EXTENSIONS:
            images_by_stem[path.stem] = path
        else:
            collection.unsupported_files.append((path, f"Unsupported file extension '{ext or '(none)'}'."))

    # Pair video thumbnails (e.g. Instaloader saves `stem.jpg` alongside `stem.mp4`)
    paired_thumbs: dict[str, Path] = {}
    standalone_images: dict[str, Path] = {}
    for stem, img_path in images_by_stem.items():
        if stem in videos_by_stem:
            paired_thumbs[stem] = img_path
        else:
            standalone_images[stem] = img_path

    media_entries: list[tuple[str, Path, MediaType, Path | None]] = []
    for stem, vid_path in videos_by_stem.items():
        media_entries.append((stem, vid_path, "video", paired_thumbs.get(stem)))
    for stem, img_path in standalone_images.items():
        media_entries.append((stem, img_path, "photo", None))

    if not media_entries:
        return

    # Load any gallery-dl `<filename>.<ext>.json` sidecars
    per_file_sidecars: dict[Path, tuple[Path, dict[str, Any]]] = {}
    for _, media_path, _, _ in media_entries:
        sidecar = files_by_name.get(f"{media_path.name}.json")
        if sidecar is not None:
            parsed = _read_json(sidecar)
            if isinstance(parsed, dict):
                per_file_sidecars[media_path] = (sidecar, parsed)

    in_post_subdir = folder != root
    grouped: dict[str, list[tuple[int, str, Path, MediaType, Path | None]]] = {}

    if in_post_subdir and _is_single_post_subdir(folder, media_entries, metadata_files):
        post_key = str(folder.relative_to(root)).replace("\\", "/")
        for idx, (stem, path, mtype, thumb) in enumerate(
            sorted(media_entries, key=lambda e: _natural_sort_key(e[0])), start=1
        ):
            slide_idx = _sidecar_slide_index(per_file_sidecars.get(path)) or _extract_slide_index(stem) or idx
            grouped.setdefault(post_key, []).append((slide_idx, stem, path, mtype, thumb))
    else:
        parsed_entries: list[tuple[str, int | None, str, Path, MediaType, Path | None, str | None]] = []
        base_counts: dict[str, int] = {}
        for stem, path, mtype, thumb in media_entries:
            sidecar_group, sidecar_num = _sidecar_group(per_file_sidecars.get(path))
            if sidecar_group:
                parsed_entries.append((sidecar_group, sidecar_num, stem, path, mtype, thumb, sidecar_group))
                base_counts[sidecar_group] = base_counts.get(sidecar_group, 0) + 1
            else:
                base, slide_idx = _split_carousel_stem(stem)
                parsed_entries.append((base, slide_idx, stem, path, mtype, thumb, None))
                if slide_idx is not None:
                    base_counts[base] = base_counts.get(base, 0) + 1

        meta_bases = {_metadata_base_stem(p) for p in metadata_files}
        for base, slide_idx, stem, path, mtype, thumb, sidecar_group in parsed_entries:
            if sidecar_group is not None:
                grouped.setdefault(sidecar_group, []).append((slide_idx or 1, stem, path, mtype, thumb))
            elif slide_idx is not None and (base_counts.get(base, 0) > 1 or base in meta_bases or base in collection_index):
                grouped.setdefault(base, []).append((slide_idx, stem, path, mtype, thumb))
            else:
                grouped.setdefault(stem, []).append((1, stem, path, mtype, thumb))

    for group_key, entries in sorted(grouped.items()):
        entries.sort(key=lambda e: (e[0], _natural_sort_key(e[1])))
        base_stem = group_key.rsplit("/", 1)[-1]
        group_sidecars = [
            per_file_sidecars[e[2]] for e in entries if e[2] in per_file_sidecars
        ]

        post = ImportedPost(
            canonical_post_key=group_key,
            collection_name=collection.name,
        )

        # Apply collection index metadata (`insta-boards`) if matching item_id
        if base_stem in collection_index:
            _apply_metadata_dict(post, collection_index[base_stem])

        # Apply gallery-dl per-file sidecars
        for spath, sdata in group_sidecars:
            _apply_metadata_dict(post, sdata)
            post.metadata_sources.append(spath)

        # Apply post-level .json.xz / .json / .txt metadata
        _apply_folder_metadata(
            post=post,
            base_stem=base_stem,
            folder=folder,
            metadata_files=metadata_files,
            use_folder_generics=in_post_subdir and len(grouped) == 1,
        )

        # Prefer canonical shortcode as post_key so multi-collection posts unify cleanly!
        if post.shortcode:
            post.canonical_post_key = post.shortcode
            if not post.source_url:
                post.source_url = f"https://www.instagram.com/p/{post.shortcode}/"

        # Materialize ordered assets
        for carousel_pos, (_, _, media_path, media_type, thumb_path) in enumerate(entries, start=1):
            sha256 = compute_sha256(media_path)
            size_bytes = media_path.stat().st_size
            probe = None
            if probe_media:
                probe = (
                    probe_video(media_path, max_video_bytes=max_video_bytes)
                    if media_type == "video"
                    else probe_image(media_path, max_photo_bytes=max_photo_bytes)
                )
                for w in probe.warnings:
                    collection.warnings.append(f"{media_path.relative_to(root)}: {w}")

            post.assets.append(
                ImportedAsset(
                    local_path=media_path,
                    media_type=media_type,
                    carousel_index=carousel_pos,
                    sha256=sha256,
                    file_size_bytes=size_bytes,
                    thumbnail_path=thumb_path,
                    probe=probe,
                )
            )

        # If no shortcode was found, fall back to content hash of first asset for cross-collection dedup
        if not post.shortcode and post.assets:
            post.canonical_post_key = f"sha256:{post.assets[0].sha256[:20]}"

        collection.posts.append(post)


def export_manifest_dict(summary: ScanSummary) -> dict[str, Any]:
    """Serialize a ScanSummary to a portable JSON-compatible manifest dict."""
    return {
        "generated_at": dt.datetime.now(tz=dt.timezone.utc).isoformat(),
        "source_root": str(summary.source_root),
        "total_collections": len(summary.collections),
        "total_posts": summary.total_posts,
        "total_assets": summary.total_assets,
        "collections": [
            {
                "name": col.name,
                "slug": col.slug,
                "source_dir": str(col.source_dir),
                "adapter": col.adapter,
                "post_count": len(col.posts),
                "photo_count": col.total_photos,
                "video_count": col.total_videos,
                "carousel_count": col.total_carousels,
                "total_bytes": col.total_bytes,
                "warnings": col.warnings,
                "posts": [
                    {
                        "canonical_post_key": post.canonical_post_key,
                        "shortcode": post.shortcode,
                        "creator_username": post.creator_username,
                        "caption": post.caption,
                        "source_url": post.source_url,
                        "posted_at": post.posted_at,
                        "saved_at": post.saved_at,
                        "is_carousel": post.is_carousel,
                        "assets": [
                            {
                                "carousel_index": a.carousel_index,
                                "media_type": a.media_type,
                                "local_path": str(a.local_path),
                                "sha256": a.sha256,
                                "file_size_bytes": a.file_size_bytes,
                                "width": a.probe.width if a.probe else None,
                                "height": a.probe.height if a.probe else None,
                                "duration_seconds": a.probe.duration_seconds if a.probe else None,
                                "has_audio": a.probe.has_audio if a.probe else None,
                                "oversized": a.probe.oversized if a.probe else False,
                            }
                            for a in post.assets
                        ],
                    }
                    for post in col.posts
                ],
            }
            for col in summary.collections
        ],
    }


def _sidecar_slide_index(entry: tuple[Path, dict[str, Any]] | None) -> int | None:
    if not entry:
        return None
    num = entry[1].get("num")
    return int(num) if isinstance(num, int) and num > 0 else None


def _sidecar_group(entry: tuple[Path, dict[str, Any]] | None) -> tuple[str | None, int | None]:
    if not entry:
        return None, None
    data = entry[1]
    group_id = (
        data.get("sidecar_shortcode")
        or data.get("post_shortcode")
        or data.get("sidecar_media_id")
        or data.get("post_id")
    )
    if group_id is None:
        return None, None
    num = data.get("num")
    return str(group_id), (int(num) if isinstance(num, int) and num > 0 else 1)


def _is_single_post_subdir(
    folder: Path,
    media_entries: list[tuple[str, Path, MediaType, Path | None]],
    metadata_files: list[Path],
) -> bool:
    generic = {
        "metadata.json",
        "info.json",
        "post.json",
        "caption.txt",
        f"{folder.name.lower()}.json",
        f"{folder.name.lower()}.json.xz",
        f"{folder.name.lower()}.txt",
    }
    if any(p.name.lower() in generic for p in metadata_files):
        return True
    if len(media_entries) == 1:
        return True
    stems = [e[0] for e in media_entries]
    if all(re.fullmatch(r"(?:slide[_-]?|img[_-]?|media[_-]?)?\d+", s, re.IGNORECASE) for s in stems):
        return True
    return False


def _split_carousel_stem(stem: str) -> tuple[str, int | None]:
    if _INSTALOADER_UTC_STEM_RE.fullmatch(stem):
        return stem, None
    match = _CAROUSEL_SUFFIX_RE.match(stem)
    if not match:
        return stem, None
    idx = int(match.group("index"))
    if idx <= 0:
        return stem, None
    return match.group("base"), idx


def _extract_slide_index(stem: str) -> int | None:
    if re.fullmatch(r"\d+", stem):
        return int(stem)
    _, idx = _split_carousel_stem(stem)
    return idx


def _metadata_base_stem(path: Path) -> str:
    if path.name.lower().endswith(".json.xz"):
        return path.name[:-8]
    return path.stem


def _natural_sort_key(text: str) -> list[int | str]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text)]


def _read_json(path: Path) -> Any:
    try:
        if path.name.lower().endswith(".json.xz"):
            with lzma.open(path, "rt", encoding="utf-8") as fh:
                return json.load(fh)
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, lzma.LZMAError, json.JSONDecodeError):
        return None


def _apply_folder_metadata(
    *,
    post: ImportedPost,
    base_stem: str,
    folder: Path,
    metadata_files: list[Path],
    use_folder_generics: bool,
) -> None:
    generic_json = {
        "metadata.json",
        "info.json",
        "post.json",
        f"{folder.name.lower()}.json",
        f"{folder.name.lower()}.json.xz",
    }
    generic_txt = {"caption.txt", f"{folder.name.lower()}.txt"}

    for path in sorted(metadata_files):
        if path in post.metadata_sources:
            continue
        name_lower = path.name.lower()
        stem = _metadata_base_stem(path)
        is_exact = stem == base_stem
        is_generic = use_folder_generics and (name_lower in generic_json or name_lower in generic_txt)
        if not (is_exact or is_generic):
            continue
        if name_lower.endswith(".json.xz") or path.suffix.lower() == ".json":
            data = _read_json(path)
            if isinstance(data, dict):
                _apply_metadata_dict(post, data)
                post.metadata_sources.append(path)
        elif path.suffix.lower() == ".txt":
            try:
                text = path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if text and not post.caption:
                post.caption = text
            post.metadata_sources.append(path)


def _apply_metadata_dict(post: ImportedPost, payload: dict[str, Any]) -> None:
    node = payload.get("node") if isinstance(payload.get("node"), dict) else payload

    if not post.caption:
        cap = _extract_caption(node) or _extract_caption(payload)
        if cap:
            post.caption = cap.strip()

    owner = node.get("owner") or node.get("user") or payload.get("owner") or payload.get("user")
    if isinstance(owner, dict):
        if not post.creator_username and isinstance(owner.get("username"), str):
            post.creator_username = owner["username"].strip().lstrip("@") or None
        if not post.creator_full_name:
            fn = owner.get("full_name") or owner.get("fullname") or owner.get("name")
            if isinstance(fn, str) and fn.strip():
                post.creator_full_name = fn.strip()

    if not post.creator_username:
        for key in ("username", "creator_username", "owner_username", "author", "creator"):
            val = node.get(key) or payload.get(key)
            if isinstance(val, str) and val.strip():
                post.creator_username = val.strip().lstrip("@")
                break

    if not post.creator_full_name:
        for key in ("fullname", "full_name", "creator_full_name"):
            val = node.get(key) or payload.get(key)
            if isinstance(val, str) and val.strip():
                post.creator_full_name = val.strip()
                break

    if not post.shortcode:
        for key in ("sidecar_shortcode", "post_shortcode", "shortcode", "code"):
            val = node.get(key) or payload.get(key)
            if isinstance(val, str) and val.strip():
                post.shortcode = val.strip()
                break

    if not post.source_url:
        for key in ("post_url", "source_url", "permalink", "instagram_url", "url"):
            val = node.get(key) or payload.get(key)
            if isinstance(val, str) and val.strip().startswith(("http://", "https://")):
                if key == "url" and "instagram.com/" not in val:
                    continue
                post.source_url = val.strip()
                break

    # Extract shortcode from source_url if still missing
    if not post.shortcode and post.source_url:
        m = re.search(r"instagram\.com/(?:[^/]+/)?(?:p|reel|tv)/([A-Za-z0-9_-]+)", post.source_url)
        if m:
            post.shortcode = m.group(1)

    if not post.posted_at:
        for key in ("taken_at_timestamp", "taken_at", "posted_at", "post_date", "date", "timestamp"):
            val = node.get(key) or payload.get(key)
            parsed = _coerce_timestamp(val)
            if parsed:
                post.posted_at = parsed
                break

    if not post.saved_at:
        for key in ("saved_at", "fetched_at", "saved_date"):
            val = node.get(key) or payload.get(key)
            parsed = _coerce_timestamp(val)
            if parsed:
                post.saved_at = parsed
                break


def _extract_caption(obj: dict[str, Any]) -> str | None:
    edges = (obj.get("edge_media_to_caption") or {}).get("edges")
    if isinstance(edges, list) and edges and isinstance(edges[0], dict):
        node = edges[0].get("node")
        if isinstance(node, dict) and isinstance(node.get("text"), str):
            return node["text"]
    cap = obj.get("caption")
    if isinstance(cap, str):
        return cap
    if isinstance(cap, dict) and isinstance(cap.get("text"), str):
        return cap["text"]
    desc = obj.get("description")
    if isinstance(desc, str):
        return desc
    return None


def _coerce_timestamp(val: Any) -> str | None:
    if isinstance(val, (int, float)) and val > 0:
        return dt.datetime.fromtimestamp(val, tz=dt.timezone.utc).isoformat()
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None
