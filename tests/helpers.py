"""Shared synthetic media fixtures and test doubles (offline, no Keychain or network calls)."""

from __future__ import annotations

import json
import lzma
import shutil
import subprocess
from pathlib import Path

from PIL import Image


class InMemoryKeyring:
    def __init__(self) -> None:
        self._data: dict[tuple[str, str], str] = {}

    def get_password(self, service_name: str, username: str) -> str | None:
        return self._data.get((service_name, username))

    def set_password(self, service_name: str, username: str, password: str) -> None:
        self._data[(service_name, username)] = password

    def delete_password(self, service_name: str, username: str) -> None:
        from keyring.errors import PasswordDeleteError

        key = (service_name, username)
        if key not in self._data:
            raise PasswordDeleteError("Not found")
        del self._data[key]


def make_image(
    path: Path,
    *,
    size: tuple[int, int] = (800, 1000),
    color: tuple[int, int, int] = (40, 110, 190),
    fmt: str | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color=color)
    resolved_fmt = fmt or {
        ".png": "PNG",
        ".webp": "WEBP",
        ".bmp": "BMP",
    }.get(path.suffix.lower(), "JPEG")
    img.save(path, format=resolved_fmt)
    return path


def make_video(
    path: Path,
    *,
    duration: float = 3.0,
    width: int = 480,
    height: int = 854,
    with_audio: bool = True,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + path.name.encode("utf-8"))
        return path

    cmd = [
        ffmpeg_bin,
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=navy:s={width}x{height}:d={duration}:r=15",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"])
    cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast"])
    if with_audio:
        cmd.extend(["-c:a", "aac", "-shortest"])
    else:
        cmd.append("-an")
    cmd.append(str(path))
    subprocess.run(cmd, check=True, capture_output=True, timeout=30)
    return path


def write_instaloader_xz(path: Path, *, caption: str, username: str, shortcode: str) -> Path:
    payload = {
        "node": {
            "shortcode": shortcode,
            "taken_at_timestamp": 1735689600,
            "owner": {"username": username, "full_name": f"{username} Name"},
            "edge_media_to_caption": {"edges": [{"node": {"text": caption}}]},
        }
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with lzma.open(path, "wt", encoding="utf-8") as fh:
        json.dump(payload, fh)
    return path
