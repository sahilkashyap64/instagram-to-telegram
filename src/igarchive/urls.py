"""Strict Instagram URL detection, validation, tracking-parameter stripping, and SSRF defense."""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass

ALLOWED_INSTAGRAM_HOSTS: frozenset[str] = frozenset(
    {
        "instagram.com",
        "www.instagram.com",
        "m.instagram.com",
    }
)

# Strict shortcode characters used by Instagram (Base64url-like alphanumeric + _ and -)
_SHORTCODE_RE = re.compile(r"^[A-Za-z0-9_-]{5,40}$")
_URL_CANDIDATE_RE = re.compile(r"https?://[^\s<>\"'()\[\]{}]+", re.IGNORECASE)
_SHELL_DANGER_RE = re.compile(r"[;&|`$<>\\]")


@dataclass(frozen=True, slots=True)
class ParsedInstagramURL:
    """Validated canonical Instagram post/reel reference."""

    shortcode: str
    kind: str  # "p" | "reel" | "tv"
    canonical_url: str
    raw_url: str


def parse_instagram_url(raw_url: str) -> ParsedInstagramURL | None:
    """Validate and canonicalize a single Instagram post/Reel/TV URL, or return None if invalid/unsafe.

    Security guarantees:
    - HTTPS (or HTTP upgraded to HTTPS) only; rejects file://, ftp://, javascript:, data:, etc.
    - Host allowlist strictly restricted to instagram.com / www.instagram.com / m.instagram.com.
    - Rejects embedded credentials (user:pass@), custom ports, path traversal (..), and shell metacharacters.
    - Strips all tracking query parameters (?igsh=..., ?utm_source=..., etc.) and fragments.
    """
    candidate = (raw_url or "").strip().rstrip(".,!?;:")
    if not candidate or len(candidate) > 512:
        return None
    if any(ch.isspace() for ch in candidate):
        return None

    try:
        parsed = urllib.parse.urlsplit(candidate)
    except ValueError:
        return None

    if parsed.scheme.lower() not in {"https", "http"}:
        return None
    if parsed.username or parsed.password or parsed.port is not None:
        return None

    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_INSTAGRAM_HOSTS:
        return None

    if ".." in parsed.path or "\\" in parsed.path or _SHELL_DANGER_RE.search(parsed.path):
        return None

    segments = [seg for seg in parsed.path.split("/") if seg]
    kind: str | None = None
    shortcode: str | None = None

    # Supported paths:
    #   /p/<shortcode>/
    #   /reel/<shortcode>/
    #   /reels/<shortcode>/
    #   /tv/<shortcode>/
    #   /<username>/p/<shortcode>/
    #   /<username>/reel/<shortcode>/
    if len(segments) >= 2 and segments[0].lower() in {"p", "reel", "reels", "tv"}:
        kind = segments[0].lower()
        shortcode = segments[1]
    elif len(segments) >= 3 and segments[1].lower() in {"p", "reel", "reels", "tv"}:
        kind = segments[1].lower()
        shortcode = segments[2]
    else:
        return None

    if not shortcode or not _SHORTCODE_RE.fullmatch(shortcode):
        return None

    canonical_kind = "reel" if kind in {"reel", "reels"} else kind
    canonical_url = f"https://www.instagram.com/{canonical_kind}/{shortcode}/"
    return ParsedInstagramURL(
        shortcode=shortcode,
        kind=canonical_kind,
        canonical_url=canonical_url,
        raw_url=candidate,
    )


def extract_instagram_urls(text: str) -> list[ParsedInstagramURL]:
    """Extract and deduplicate valid canonical Instagram URLs from arbitrary message text."""
    if not text:
        return []
    found: list[ParsedInstagramURL] = []
    seen: set[str] = set()
    for match in _URL_CANDIDATE_RE.finditer(text):
        parsed = parse_instagram_url(match.group(0))
        if parsed and parsed.shortcode not in seen:
            seen.add(parsed.shortcode)
            found.append(parsed)
    return found


def has_any_url(text: str) -> bool:
    """Return True if text contains any http(s) URL (used to distinguish invalid URLs from plain chat)."""
    return bool(text and _URL_CANDIDATE_RE.search(text))
