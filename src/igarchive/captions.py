"""Plain-text Telegram caption formatter with 1024-char media limit & 4096-char overflow splitting."""

from __future__ import annotations

from dataclasses import dataclass

from igarchive.config import TELEGRAM_MAX_CAPTION_LENGTH, TELEGRAM_MAX_MESSAGE_LENGTH


@dataclass(slots=True)
class FormattedCaption:
    """Caption attached to the media message plus optional overflow plain-text follow-ups."""

    media_caption: str
    overflow_messages: list[str]


def format_post_caption(
    *,
    collection_name: str,
    creator_username: str | None = None,
    original_caption: str = "",
    source_url: str | None = None,
    batch_note: str | None = None,
    max_caption_len: int = TELEGRAM_MAX_CAPTION_LENGTH,
    max_message_len: int = TELEGRAM_MAX_MESSAGE_LENGTH,
) -> FormattedCaption:
    """Build a safe plain-text caption preserving creator, caption, source URL, and collection.

    Untrusted Instagram captions are sent as plain text (no parse_mode) so arbitrary
    Markdown/HTML characters can never break Telegram API calls or inject formatting.
    """
    sections: list[str] = []
    if creator_username:
        handle = creator_username.strip().lstrip("@")
        sections.append(f"Creator: @{handle}")

    cleaned_caption = (original_caption or "").strip()
    if cleaned_caption:
        sections.append(cleaned_caption)

    if source_url:
        sections.append(f"Source: {source_url.strip()}")

    col_line = f"Saved collection: {collection_name.strip()}"
    if batch_note:
        col_line = f"{col_line} ({batch_note})"
    sections.append(col_line)

    full_text = "\n\n".join(sections)

    if len(full_text) <= max_caption_len:
        return FormattedCaption(media_caption=full_text, overflow_messages=[])

    # Keep header + attribution footer inside the media caption if possible, and put full
    # overflow caption cleanly into follow-up message(s) in the same topic.
    header = f"Creator: @{creator_username.strip().lstrip('@')}" if creator_username else ""
    footer_parts: list[str] = []
    if source_url:
        footer_parts.append(f"Source: {source_url.strip()}")
    footer_parts.append(col_line)
    footer = "\n".join(footer_parts)

    continuation_marker = "\n\n[Full caption continues below]"
    fixed_len = len(footer) + len(continuation_marker) + (len(header) + 2 if header else 0) + 4
    caption_budget = max_caption_len - fixed_len

    if cleaned_caption and caption_budget >= 60:
        preview, remainder = _split_at_boundary(cleaned_caption, caption_budget)
        media_parts = [p for p in (header, preview + "…", footer) if p]
        media_caption = "\n\n".join(media_parts)
        if len(media_caption) + len(continuation_marker) <= max_caption_len:
            media_caption += continuation_marker
        overflow_text = f"Full caption ({collection_name}):\n\n{cleaned_caption}"
        if source_url and source_url not in media_caption:
            overflow_text += f"\n\nSource: {source_url}"
        overflow_messages = _chunk_text(overflow_text, max_message_len)
        return FormattedCaption(media_caption=media_caption[:max_caption_len], overflow_messages=overflow_messages)

    # Fallback when metadata itself is unusually long
    first_chunk, rest = _split_at_boundary(full_text, max_caption_len - 1)
    overflow_messages = _chunk_text(rest, max_message_len) if rest else []
    return FormattedCaption(media_caption=first_chunk + "…", overflow_messages=overflow_messages)


def _split_at_boundary(text: str, limit: int) -> tuple[str, str]:
    if len(text) <= limit:
        return text, ""
    cut = text[:limit]
    # Prefer newline or space boundary
    for sep in ("\n", " "):
        idx = cut.rfind(sep)
        if idx > int(limit * 0.6):
            return text[:idx].rstrip(), text[idx:].lstrip()
    return cut.rstrip(), text[limit:].lstrip()


def _chunk_text(text: str, max_len: int) -> list[str]:
    chunks: list[str] = []
    remaining = text.strip()
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        head, tail = _split_at_boundary(remaining, max_len)
        chunks.append(head)
        remaining = tail
    return chunks
