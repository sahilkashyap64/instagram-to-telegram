"""Local media probing (Pillow + ffprobe) and non-destructive FFmpeg/Pillow derivative generation."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from igarchive.config import (
    COMPATIBLE_AUDIO_CODECS,
    COMPATIBLE_VIDEO_CODECS,
    CONVERTIBLE_IMAGE_EXTENSIONS,
    DEFAULT_DERIVATIVES_DIR,
    TELEGRAM_MAX_PHOTO_BYTES,
    TELEGRAM_MAX_VIDEO_BYTES,
)
from igarchive.models import MediaProbe


class MediaProcessingError(RuntimeError):
    """Raised when local FFmpeg/Pillow derivative processing fails."""


def probe_image(path: Path, max_photo_bytes: int = TELEGRAM_MAX_PHOTO_BYTES) -> MediaProbe:
    """Inspect a local image without modifying it."""
    size_bytes = path.stat().st_size
    warnings: list[str] = []
    ext = path.suffix.lower()

    if size_bytes == 0:
        warnings.append("Image file is empty (0 bytes).")
        return MediaProbe(media_type="photo", file_size_bytes=0, warnings=warnings, probe_available=False)

    oversized = size_bytes > max_photo_bytes
    if oversized:
        warnings.append(
            f"Image size ({size_bytes / (1024 * 1024):.1f} MB) exceeds Telegram sendPhoto limit "
            f"({max_photo_bytes / (1024 * 1024):.0f} MB); use --as-document or a derivative copy."
        )

    try:
        with Image.open(path) as img:
            width, height = img.size
            fmt = (img.format or "").upper()
            needs_conversion = ext in CONVERTIBLE_IMAGE_EXTENSIONS or fmt not in {"JPEG", "JPG", "PNG"}
            if needs_conversion:
                warnings.append(
                    f"Image format '{fmt or ext}' will be converted to a separate JPEG copy for Telegram sendPhoto (original preserved)."
                )
            return MediaProbe(
                media_type="photo",
                file_size_bytes=size_bytes,
                width=width,
                height=height,
                image_format=fmt or ext.lstrip(".").upper(),
                needs_conversion=needs_conversion,
                oversized=oversized,
                warnings=warnings,
                probe_available=True,
            )
    except (UnidentifiedImageError, OSError) as exc:
        warnings.append(f"Unable to decode image: {exc}")
        return MediaProbe(
            media_type="photo",
            file_size_bytes=size_bytes,
            oversized=oversized,
            warnings=warnings,
            probe_available=False,
        )


def probe_video(
    path: Path,
    max_video_bytes: int = TELEGRAM_MAX_VIDEO_BYTES,
    ffprobe_bin: str | None = None,
) -> MediaProbe:
    """Inspect a local video with ffprobe (codec, audio, duration, dimensions, orientation, size)."""
    size_bytes = path.stat().st_size
    warnings: list[str] = []

    if size_bytes == 0:
        warnings.append("Video file is empty (0 bytes).")
        return MediaProbe(media_type="video", file_size_bytes=0, warnings=warnings, probe_available=False)

    oversized = size_bytes > max_video_bytes
    if oversized:
        warnings.append(
            f"Video size ({size_bytes / (1024 * 1024):.1f} MB) exceeds Telegram limit "
            f"({max_video_bytes / (1024 * 1024):.0f} MB); skipped by default (use --compress-oversized or local Bot API server)."
        )

    executable = ffprobe_bin or shutil.which("ffprobe")
    if not executable:
        warnings.append("ffprobe not found on PATH; install ffmpeg (`brew install ffmpeg`) for full video inspection.")
        return MediaProbe(
            media_type="video",
            file_size_bytes=size_bytes,
            oversized=oversized,
            warnings=warnings,
            probe_available=False,
        )

    cmd = [
        executable,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        completed = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=25)
        payload = json.loads(completed.stdout or "{}")
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError) as exc:
        warnings.append(f"ffprobe failed: {exc}")
        return MediaProbe(
            media_type="video",
            file_size_bytes=size_bytes,
            oversized=oversized,
            warnings=warnings,
            probe_available=False,
        )

    streams = payload.get("streams") or []
    fmt_info = payload.get("format") or {}
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    width: int | None = None
    height: int | None = None
    video_codec: str | None = None
    duration_seconds: float | None = None
    container = str(fmt_info.get("format_name") or "").lower() or None

    if video_stream:
        raw_w = video_stream.get("width")
        raw_h = video_stream.get("height")
        if raw_w and raw_h:
            width = int(raw_w)
            height = int(raw_h)
            rotation = _extract_rotation(video_stream)
            if rotation in {90, 270, -90, -270}:
                width, height = height, width
        video_codec = (video_stream.get("codec_name") or "").lower() or None
        raw_dur = video_stream.get("duration") or fmt_info.get("duration")
        if raw_dur is not None:
            try:
                duration_seconds = float(raw_dur)
            except (TypeError, ValueError):
                duration_seconds = None
    else:
        warnings.append("No video stream detected.")

    has_audio = audio_stream is not None
    audio_codec = (audio_stream.get("codec_name") or "").lower() if audio_stream else None

    is_mp4_ext = path.suffix.lower() == ".mp4"
    video_compat = video_codec in COMPATIBLE_VIDEO_CODECS if video_codec else False
    audio_compat = (not has_audio) or (audio_codec in COMPATIBLE_AUDIO_CODECS)

    needs_remux = (not is_mp4_ext) and video_compat and audio_compat
    needs_conversion = bool(video_stream) and not (video_compat and audio_compat)

    if needs_remux:
        warnings.append(f"Video container '{path.suffix}' can be losslessly remuxed to MP4 for Telegram streaming.")
    elif needs_conversion:
        warnings.append(
            f"Codecs ({video_codec or '?'}/{audio_codec or 'none'}) will be transcoded to a separate H.264/AAC MP4 copy (original preserved)."
        )
    if not has_audio:
        warnings.append("No audio track detected in video.")

    return MediaProbe(
        media_type="video",
        file_size_bytes=size_bytes,
        width=width,
        height=height,
        duration_seconds=duration_seconds,
        video_codec=video_codec,
        audio_codec=audio_codec,
        has_audio=has_audio,
        container_format=container,
        needs_conversion=needs_conversion,
        needs_remux=needs_remux,
        oversized=oversized,
        warnings=warnings,
        probe_available=True,
    )


def prepare_photo_for_upload(
    original_path: Path,
    sha256: str,
    probe: MediaProbe | None,
    *,
    as_document: bool = False,
    derivatives_dir: Path = DEFAULT_DERIVATIVES_DIR,
) -> Path:
    """Return path to upload for an image, creating a JPEG derivative only when needed."""
    if as_document:
        return original_path
    needs_convert = (
        probe.needs_conversion
        if probe is not None
        else original_path.suffix.lower() in CONVERTIBLE_IMAGE_EXTENSIONS
    )
    if not needs_convert:
        return original_path

    derivatives_dir.mkdir(parents=True, exist_ok=True)
    out_path = derivatives_dir / f"{sha256[:16]}_{original_path.stem}.jpg"
    if out_path.exists() and out_path.stat().st_size > 0:
        return out_path

    try:
        with Image.open(original_path) as raw_img:
            oriented = ImageOps.exif_transpose(raw_img)
            if oriented.mode not in {"RGB", "L"}:
                oriented = oriented.convert("RGB")
            oriented.save(out_path, format="JPEG", quality=92, optimize=True)
    except OSError as exc:
        raise MediaProcessingError(f"Failed converting {original_path.name} to JPEG: {exc}") from exc
    return out_path


def prepare_video_for_upload(
    original_path: Path,
    sha256: str,
    probe: MediaProbe | None,
    *,
    max_video_bytes: int = TELEGRAM_MAX_VIDEO_BYTES,
    compress_oversized: bool = False,
    derivatives_dir: Path = DEFAULT_DERIVATIVES_DIR,
    ffmpeg_bin: str | None = None,
) -> tuple[Path, MediaProbe | None]:
    """Prepare a Telegram-compatible MP4 without modifying the original file.

    - Compatible MP4 within size limit: returned untouched.
    - Compatible codecs in non-MP4 container: losslessly remuxed to MP4 (`-c copy -movflags +faststart`).
    - Incompatible codecs: transcoded to H.264/AAC MP4 preserving orientation, aspect ratio, and audio.
    - Oversized video: only compressed if `compress_oversized=True`.
    """
    current_probe = probe or probe_video(original_path, max_video_bytes=max_video_bytes)

    if current_probe.oversized and not compress_oversized:
        raise MediaProcessingError(
            f"Video exceeds limit ({current_probe.file_size_bytes} > {max_video_bytes} bytes)."
        )

    if not current_probe.needs_remux and not current_probe.needs_conversion and not current_probe.oversized:
        return original_path, current_probe

    executable = ffmpeg_bin or shutil.which("ffmpeg")
    if not executable:
        raise MediaProcessingError(
            "ffmpeg not found on PATH; install ffmpeg (`brew install ffmpeg`) to remux/convert videos."
        )

    derivatives_dir.mkdir(parents=True, exist_ok=True)
    suffix = "compressed" if current_probe.oversized else ("remux" if current_probe.needs_remux else "compat")
    out_path = derivatives_dir / f"{sha256[:16]}_{original_path.stem}_{suffix}.mp4"

    if out_path.exists() and out_path.stat().st_size > 0:
        reprobed = probe_video(out_path, max_video_bytes=max_video_bytes)
        if not reprobed.oversized:
            return out_path, reprobed

    if current_probe.needs_remux and not current_probe.oversized:
        cmd = [
            executable,
            "-y",
            "-i",
            str(original_path),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
    elif current_probe.oversized and compress_oversized:
        # Target ~90% of max size based on duration; never crop, keep aspect ratio & audio
        duration = max(current_probe.duration_seconds or 30.0, 1.0)
        target_total_bps = int((max_video_bytes * 0.88 * 8) / duration)
        audio_bps = 96_000 if current_probe.has_audio else 0
        video_bps = max(250_000, target_total_bps - audio_bps)
        cmd = [
            executable,
            "-y",
            "-i",
            str(original_path),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "medium",
            "-b:v",
            str(video_bps),
            "-maxrate",
            str(int(video_bps * 1.2)),
            "-bufsize",
            str(int(video_bps * 2)),
            "-movflags",
            "+faststart",
        ]
        if current_probe.has_audio:
            cmd.extend(["-c:a", "aac", "-b:a", "96k"])
        else:
            cmd.append("-an")
        cmd.append(str(out_path))
    else:
        # Compatible H.264 + AAC derivative without cropping
        cmd = [
            executable,
            "-y",
            "-i",
            str(original_path),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "20",
            "-preset",
            "medium",
            "-movflags",
            "+faststart",
        ]
        if current_probe.has_audio:
            cmd.extend(["-c:a", "aac", "-b:a", "128k"])
        else:
            cmd.append("-an")
        cmd.append(str(out_path))

    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=600)
    except subprocess.SubprocessError as exc:
        out_path.unlink(missing_ok=True)
        raise MediaProcessingError(f"FFmpeg processing failed for {original_path.name}: {exc}") from exc

    reprobed = probe_video(out_path, max_video_bytes=max_video_bytes)
    if reprobed.oversized:
        raise MediaProcessingError(
            f"Compressed derivative for {original_path.name} is still {reprobed.file_size_bytes / (1024 * 1024):.1f} MB "
            f"(limit {max_video_bytes / (1024 * 1024):.0f} MB)."
        )
    return out_path, reprobed


def _extract_rotation(video_stream: dict) -> int:
    tags = video_stream.get("tags") or {}
    if "rotate" in tags:
        try:
            return int(tags["rotate"]) % 360
        except (TypeError, ValueError):
            pass
    for side_data in video_stream.get("side_data_list") or []:
        if "rotation" in side_data:
            try:
                return int(side_data["rotation"]) % 360
            except (TypeError, ValueError):
                pass
    return 0
