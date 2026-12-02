"""Safe on-demand Instagram post/Reel/carousel downloader via gallery-dl (no shell, no third-party APIs)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from igarchive.credentials import redact_secret
from igarchive.urls import ParsedInstagramURL


class DownloadError(RuntimeError):
    """Raised when downloading an authorized Instagram post fails."""


def find_gallery_dl() -> str | None:
    """Locate gallery-dl inside the active venv (without resolving symlinks) or PATH."""
    venv_candidate = Path(sys.executable).parent / "gallery-dl"
    if venv_candidate.exists() and venv_candidate.is_file():
        return str(venv_candidate)
    return shutil.which("gallery-dl")


class GalleryDLDownloader:
    """Downloads a single validated Instagram URL into a local directory using gallery-dl."""

    def __init__(
        self,
        *,
        downloads_root: Path,
        cookies_file: Path | None = None,
        cookies_from_browser: str | None = None,
        gallery_dl_bin: str | None = None,
        timeout_seconds: float = 180.0,
    ) -> None:
        self.downloads_root = downloads_root.expanduser().resolve()
        self.cookies_file = cookies_file.expanduser().resolve() if cookies_file else None
        self.cookies_from_browser = cookies_from_browser.strip() if cookies_from_browser else None
        self.gallery_dl_bin = gallery_dl_bin
        self.timeout_seconds = timeout_seconds

    def download_post(self, parsed_url: ParsedInstagramURL, collection_slug: str) -> Path:
        """Download authorized media + JSON metadata for one canonical Instagram URL.

        Never uses shell=True and always places `--` before the URL to prevent argument injection.
        """
        executable = self.gallery_dl_bin or find_gallery_dl()
        if not executable:
            raise DownloadError(
                "gallery-dl executable not found. Install it in the venv (`uv pip install gallery-dl`)."
            )

        target_dir = self.downloads_root / collection_slug / parsed_url.shortcode
        target_dir.mkdir(parents=True, exist_ok=True)

        cmd: list[str] = [
            executable,
            "--write-metadata",
            "-D",
            str(target_dir),
            "-o",
            "extractor.instagram.filename={post_shortcode}_{num:>02}.{extension}",
            "-o",
            "extractor.instagram.videos=true",
        ]
        if self.cookies_file is not None:
            if not self.cookies_file.exists():
                raise DownloadError(f"Configured cookies.txt file not found: {self.cookies_file}")
            cmd.extend(["--cookies", str(self.cookies_file)])
        elif self.cookies_from_browser:
            cmd.extend(["--cookies-from-browser", self.cookies_from_browser])

        cmd.extend(["--", parsed_url.canonical_url])

        try:
            completed = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=self.timeout_seconds,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise DownloadError(
                f"Timed out downloading {parsed_url.shortcode} after {int(self.timeout_seconds)}s."
            ) from exc
        except OSError as exc:
            raise DownloadError(f"Failed executing gallery-dl: {exc}") from exc

        if completed.returncode != 0:
            stderr = redact_secret((completed.stderr or completed.stdout or "").strip())
            if "login" in stderr.lower() or "401" in stderr or "cookie" in stderr.lower():
                raise DownloadError(
                    "Instagram required authentication or rejected cookies (cannot access private/restricted post without valid authorized cookies)."
                )
            if "429" in stderr or "rate" in stderr.lower():
                raise DownloadError("Instagram rate limit encountered; wait a bit and use /retry.")
            raise DownloadError(f"gallery-dl failed (exit {completed.returncode}): {stderr[:300]}")

        media_files = [
            p
            for p in target_dir.iterdir()
            if p.is_file() and not p.name.endswith(".json") and not p.name.startswith(".")
        ]
        if not media_files:
            raise DownloadError(
                f"No downloadable media found for {parsed_url.shortcode} (post may be deleted, unavailable, or private)."
            )

        return target_dir
