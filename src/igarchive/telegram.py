"""Telegram Bot API client with strict private-forum safety, 429 retry_after, and ambiguous-timeout handling."""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from igarchive.config import (
    DEFAULT_TELEGRAM_API_BASE,
    TELEGRAM_MAX_MEDIA_GROUP_ITEMS,
    TELEGRAM_MAX_TOPIC_NAME_LENGTH,
    TELEGRAM_MIN_MEDIA_GROUP_ITEMS,
)
from igarchive.credentials import redact_secret


class TelegramAPIError(RuntimeError):
    """Base error for Telegram Bot API calls (always token-redacted)."""

    def __init__(self, message: str, error_code: int | None = None, payload: Any = None) -> None:
        super().__init__(redact_secret(message))
        self.error_code = error_code
        self.payload = payload


class TelegramAuthError(TelegramAPIError):
    """Raised on 401/403 authentication or lost administrator/topic permissions."""


class TelegramDestinationError(TelegramAPIError):
    """Raised when destination group/topic is invalid, public, or missing forum capability."""


class TelegramWebhookConflictError(TelegramAPIError):
    """Raised on HTTP 409 when getUpdates conflicts with an active webhook (never auto-deleted)."""


class TelegramRateLimitError(TelegramAPIError):
    """Raised when HTTP 429 retries are exhausted."""


class TelegramAmbiguousUploadError(TelegramAPIError):
    """Raised when a mutating upload timed out after transmission (message may already exist!)."""


@dataclass(slots=True)
class MediaGroupUploadItem:
    media_type: str  # "photo" | "video"
    file_path: Path | None = None
    file_id: str | None = None
    caption: str | None = None
    width: int | None = None
    height: int | None = None
    duration: int | None = None
    supports_streaming: bool = True


@dataclass(slots=True)
class TelegramUploadedFile:
    message_id: int
    file_id: str | None
    file_unique_id: str | None
    media_group_id: str | None = None


def sanitize_topic_name(name: str, existing_names: set[str] | None = None) -> str:
    """Normalize a collection name into a valid Telegram topic title (1–128 chars, Unicode/emoji safe)."""
    cleaned = " ".join(name.replace("\r", " ").replace("\n", " ").split()).strip()
    if not cleaned:
        cleaned = "Untitled Collection"

    if len(cleaned) > TELEGRAM_MAX_TOPIC_NAME_LENGTH:
        cleaned = cleaned[: TELEGRAM_MAX_TOPIC_NAME_LENGTH - 1].rstrip() + "…"

    if not existing_names:
        return cleaned

    lowered = {n.lower() for n in existing_names}
    if cleaned.lower() not in lowered:
        return cleaned

    counter = 2
    while True:
        suffix = f" ({counter})"
        budget = TELEGRAM_MAX_TOPIC_NAME_LENGTH - len(suffix)
        candidate = cleaned[:budget].rstrip() + suffix
        if candidate.lower() not in lowered:
            return candidate
        counter += 1


def build_telegram_message_link(chat_id: int, message_thread_id: int | None, message_id: int) -> str:
    """Build a direct Telegram message link (`https://t.me/c/<internal_id>/<thread>/<msg>`) for private supergroups."""
    raw = str(chat_id)
    internal = raw[4:] if raw.startswith("-100") else raw.lstrip("-")
    if message_thread_id and message_thread_id > 1:
        return f"https://t.me/c/{internal}/{message_thread_id}/{message_id}"
    return f"https://t.me/c/{internal}/{message_id}"


def extract_file_ids(message: dict[str, Any]) -> tuple[str | None, str | None]:
    """Extract (file_id, file_unique_id) from a Telegram Message object."""
    if isinstance(message.get("video"), dict):
        return message["video"].get("file_id"), message["video"].get("file_unique_id")
    if isinstance(message.get("document"), dict):
        return message["document"].get("file_id"), message["document"].get("file_unique_id")
    photos = message.get("photo")
    if isinstance(photos, list) and photos:
        largest = photos[-1]
        if isinstance(largest, dict):
            return largest.get("file_id"), largest.get("file_unique_id")
    return None, None


class TelegramClient:
    """Minimal, auditable HTTP client for the official Telegram Bot API."""

    def __init__(
        self,
        bot_token: str,
        *,
        api_base_url: str = DEFAULT_TELEGRAM_API_BASE,
        allowed_chat_id: int | None = None,
        allowed_chat_ids: set[int] | None = None,
        allowed_reply_chat_ids: set[int] | None = None,
        http_client: httpx.Client | None = None,
        max_retries: int = 4,
        base_backoff_seconds: float = 2.0,
        request_timeout: float = 30.0,
        upload_timeout: float = 180.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        jitter_fn: Callable[[], float] | None = None,
    ) -> None:
        if not bot_token or not bot_token.strip():
            raise TelegramAuthError("Telegram bot token is missing. Run `python -m igarchive setup`.")
        self._bot_token = bot_token.strip()
        self.api_base_url = api_base_url.rstrip("/")
        self.allowed_chat_id = allowed_chat_id
        self.allowed_chat_ids: set[int] | None = set(allowed_chat_ids) if allowed_chat_ids is not None else (
            {int(allowed_chat_id)} if allowed_chat_id is not None else None
        )
        self.allowed_reply_chat_ids = set(allowed_reply_chat_ids) if allowed_reply_chat_ids else None
        self.max_retries = max_retries
        self.base_backoff_seconds = base_backoff_seconds
        self.request_timeout = request_timeout
        self.upload_timeout = upload_timeout
        self._sleep = sleep_fn
        self._jitter = jitter_fn or (lambda: random.uniform(0.0, 0.5))

        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(timeout=request_timeout)

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> TelegramClient:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _endpoint(self, method: str) -> str:
        return f"{self.api_base_url}/bot{self._bot_token}/{method}"

    def allow_destination_chat(self, chat_id: int) -> None:
        """Dynamically allow a newly verified private forum supergroup for multi-friend mode."""
        if self.allowed_chat_ids is not None:
            self.allowed_chat_ids.add(int(chat_id))
        if self.allowed_reply_chat_ids is not None:
            self.allowed_reply_chat_ids.add(int(chat_id))

    def allow_reply_chat(self, chat_id: int) -> None:
        if self.allowed_reply_chat_ids is not None:
            self.allowed_reply_chat_ids.add(int(chat_id))

    def _enforce_chat_guard(self, chat_id: int) -> None:
        if self.allowed_chat_ids is not None and int(chat_id) not in self.allowed_chat_ids:
            raise TelegramDestinationError(
                f"Refused request targeting chat_id={chat_id}; configured private archive chat_id(s): {sorted(self.allowed_chat_ids)}."
            )

    def _enforce_reply_chat_guard(self, chat_id: int) -> None:
        if self.allowed_reply_chat_ids is not None:
            if int(chat_id) not in self.allowed_reply_chat_ids:
                raise TelegramDestinationError(
                    f"Refused bot reply targeting unauthorized chat_id={chat_id}."
                )
        elif self.allowed_chat_ids is not None and int(chat_id) not in self.allowed_chat_ids:
            raise TelegramDestinationError(
                f"Refused bot reply targeting chat_id={chat_id}; configured archive chat_id(s): {sorted(self.allowed_chat_ids)}."
            )

    def _enforce_thread_guard(self, message_thread_id: int | None) -> int:
        if message_thread_id is None or int(message_thread_id) <= 1:
            raise TelegramDestinationError(
                "Refused upload without a valid non-General forum topic message_thread_id. "
                "Archive media is never sent to General as a fallback."
            )
        return int(message_thread_id)

    def _call(
        self,
        method: str,
        *,
        data: dict[str, Any] | None = None,
        files_builder: Callable[[], tuple[list[tuple[str, Any]], list[Any]]] | None = None,
        is_mutating_upload: bool = False,
        timeout: float | None = None,
    ) -> Any:
        url = self._endpoint(method)
        req_timeout = timeout or (self.upload_timeout if is_mutating_upload else self.request_timeout)

        for attempt in range(self.max_retries + 1):
            opened_handles: list[Any] = []
            try:
                files = None
                if files_builder is not None:
                    files, opened_handles = files_builder()
                response = self._http.post(url, data=data, files=files, timeout=req_timeout)
            except httpx.ConnectError as exc:
                # Safe to retry: connection was never established, so Telegram did not receive the message.
                if attempt >= self.max_retries:
                    raise TelegramAPIError(f"Could not connect to Telegram for {method}: {exc}") from exc
                self._sleep(self._backoff(attempt))
                continue
            except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError, httpx.ReadError) as exc:
                if is_mutating_upload:
                    # Do NOT blindly retry: Telegram may have already created the message!
                    raise TelegramAmbiguousUploadError(
                        f"Ambiguous network outcome during {method}: {exc}. "
                        "Marked as uncertain to avoid duplicate messages; verify in Telegram before retrying."
                    ) from exc
                if attempt >= self.max_retries:
                    raise TelegramAPIError(f"Network timeout calling {method}: {exc}") from exc
                self._sleep(self._backoff(attempt))
                continue
            except httpx.TransportError as exc:
                if is_mutating_upload:
                    raise TelegramAmbiguousUploadError(
                        f"Ambiguous transport error during {method}: {exc}."
                    ) from exc
                if attempt >= self.max_retries:
                    raise TelegramAPIError(f"Transport error calling {method}: {exc}") from exc
                self._sleep(self._backoff(attempt))
                continue
            finally:
                for fh in opened_handles:
                    try:
                        fh.close()
                    except OSError:
                        pass

            payload = _safe_json(response)
            ok = isinstance(payload, dict) and payload.get("ok") is True
            if response.status_code == 200 and ok:
                return payload["result"]

            error_code = (
                int(payload.get("error_code"))
                if isinstance(payload, dict) and isinstance(payload.get("error_code"), int)
                else response.status_code
            )
            description = (
                str(payload.get("description"))
                if isinstance(payload, dict) and payload.get("description")
                else response.text
            )
            desc_lower = description.lower()

            # 409 webhook conflict on getUpdates (NEVER auto-delete!)
            if error_code == 409 and method == "getUpdates":
                raise TelegramWebhookConflictError(
                    "Webhook conflict (HTTP 409): this bot currently has an active webhook, so getUpdates is blocked. "
                    "Resolve or remove the webhook explicitly if you intend to use polling; igarchive will not delete it automatically. "
                    f"Details: {description}",
                    error_code=409,
                    payload=payload,
                )

            # 401 / 403 authentication or permission loss -> stop immediately
            if error_code in {401, 403} or "not enough rights" in desc_lower or "kicked" in desc_lower:
                raise TelegramAuthError(
                    f"Telegram authorization/permission failure ({error_code}) on {method}: {description}",
                    error_code=error_code,
                    payload=payload,
                )

            # Invalid chat / topic deleted / forum disabled -> stop immediately
            if error_code == 400 and any(
                phrase in desc_lower
                for phrase in ("chat not found", "message thread not found", "chat is not a forum", "topic_deleted")
            ):
                raise TelegramDestinationError(
                    f"Destination group or forum topic is invalid ({error_code}) on {method}: {description}",
                    error_code=error_code,
                    payload=payload,
                )

            # 429 Too Many Requests -> obey parameters.retry_after
            if error_code == 429:
                if attempt >= self.max_retries:
                    raise TelegramRateLimitError(
                        f"Telegram rate limit (429) persisted on {method} after {self.max_retries} retries: {description}",
                        error_code=429,
                        payload=payload,
                    )
                retry_after = _extract_retry_after(payload)
                wait = (retry_after + 1.0) if retry_after is not None else self._backoff(attempt)
                self._sleep(wait)
                continue

            # Transient 5xx errors
            if error_code in {500, 502, 503, 504}:
                if is_mutating_upload:
                    raise TelegramAmbiguousUploadError(
                        f"Telegram server error ({error_code}) during {method}: {description}"
                    )
                if attempt >= self.max_retries:
                    raise TelegramAPIError(
                        f"Telegram server error ({error_code}) on {method}: {description}",
                        error_code=error_code,
                        payload=payload,
                    )
                self._sleep(self._backoff(attempt))
                continue

            raise TelegramAPIError(
                f"Telegram API error ({error_code}) on {method}: {description}",
                error_code=error_code,
                payload=payload,
            )

        raise TelegramAPIError(f"Telegram request failed unexpectedly: {method}")

    def _backoff(self, attempt: int) -> float:
        return min(60.0, (self.base_backoff_seconds * (2**attempt)) + self._jitter())

    # --- Bot & Group Verification Methods ---

    def get_me(self) -> dict[str, Any]:
        return self._call("getMe")

    def get_updates(self, *, offset: int | None = None, timeout: int = 5, limit: int = 50) -> list[dict[str, Any]]:
        data: dict[str, Any] = {"timeout": timeout, "limit": limit}
        if offset is not None:
            data["offset"] = offset
        result = self._call("getUpdates", data=data, timeout=max(self.request_timeout, timeout + 10))
        return result if isinstance(result, list) else []

    def get_chat(self, chat_id: int) -> dict[str, Any]:
        return self._call("getChat", data={"chat_id": str(chat_id)})

    def get_chat_member(self, chat_id: int, user_id: int) -> dict[str, Any]:
        return self._call("getChatMember", data={"chat_id": str(chat_id), "user_id": str(user_id)})

    def verify_private_forum_destination(
        self,
        chat_id: int,
        bot_id: int | None = None,
        *,
        enforce_allowlist: bool = True,
    ) -> dict[str, Any]:
        """Verify chat is a private supergroup with forum Topics enabled and bot has admin topic rights."""
        if enforce_allowlist:
            self._enforce_chat_guard(chat_id)
        if bot_id is None:
            me = self.get_me()
            bot_id = int(me["id"])

        chat = self.get_chat(chat_id)
        if chat.get("type") != "supergroup":
            raise TelegramDestinationError(
                f"Destination chat {chat_id} has type '{chat.get('type')}'; a private supergroup with Topics is required."
            )
        if chat.get("username"):
            raise TelegramDestinationError(
                f"Destination group '{chat.get('title')}' is publicly discoverable (@{chat.get('username')}). "
                "Refusing to bind or upload to a public group."
            )
        if not chat.get("is_forum"):
            raise TelegramDestinationError(
                f"Destination supergroup '{chat.get('title')}' does not have Forum Topics enabled (is_forum=false)."
            )

        member = self.get_chat_member(chat_id, bot_id)
        status = str(member.get("status", "")).lower()
        if status not in {"administrator", "creator"}:
            raise TelegramAuthError(
                f"Bot is not an administrator in '{chat.get('title')}' (status='{status}'). "
                "Promote the bot to Administrator with Manage Topics enabled."
            )
        if status == "administrator" and not member.get("can_manage_topics"):
            raise TelegramAuthError(
                f"Bot is an administrator in '{chat.get('title')}', but lacks the 'can_manage_topics' permission."
            )

        return {"chat": chat, "member": member, "bot_id": bot_id}

    # --- Forum Topics ---

    def create_forum_topic(self, chat_id: int, name: str) -> dict[str, Any]:
        self._enforce_chat_guard(chat_id)
        safe_name = sanitize_topic_name(name)
        return self._call(
            "createForumTopic",
            data={"chat_id": str(chat_id), "name": safe_name},
        )

    # --- Native Uploads (always scoped to a verified message_thread_id) ---

    def send_message(self, *, chat_id: int, message_thread_id: int, text: str) -> dict[str, Any]:
        self._enforce_chat_guard(chat_id)
        thread_id = self._enforce_thread_guard(message_thread_id)
        return self._call(
            "sendMessage",
            data={
                "chat_id": str(chat_id),
                "message_thread_id": str(thread_id),
                "text": text,
                "disable_web_page_preview": "true",
            },
            is_mutating_upload=True,
        )

    def send_bot_reply(
        self,
        *,
        chat_id: int,
        text: str,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send a plain-text status/menu message to the allowlisted owner DM or archive topic."""
        self._enforce_reply_chat_guard(chat_id)
        data: dict[str, Any] = {
            "chat_id": str(chat_id),
            "text": text[:4096],
            "disable_web_page_preview": "true",
        }
        if message_thread_id is not None and message_thread_id > 1:
            data["message_thread_id"] = str(int(message_thread_id))
        if reply_to_message_id is not None:
            data["reply_to_message_id"] = str(int(reply_to_message_id))
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        return self._call("sendMessage", data=data)

    def edit_message_text(
        self,
        *,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._enforce_reply_chat_guard(chat_id)
        data: dict[str, Any] = {
            "chat_id": str(chat_id),
            "message_id": str(int(message_id)),
            "text": text[:4096],
            "disable_web_page_preview": "true",
        }
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        return self._call("editMessageText", data=data)

    def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> Any:
        data: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            data["text"] = text[:200]
        return self._call("answerCallbackQuery", data=data)

    def delete_message(self, *, chat_id: int, message_id: int) -> Any:
        self._enforce_chat_guard(chat_id)
        return self._call(
            "deleteMessage",
            data={"chat_id": str(chat_id), "message_id": str(int(message_id))},
        )

    def send_photo(
        self,
        *,
        chat_id: int,
        message_thread_id: int,
        photo_path: Path | None = None,
        file_id: str | None = None,
        caption: str | None = None,
    ) -> TelegramUploadedFile:
        self._enforce_chat_guard(chat_id)
        thread_id = self._enforce_thread_guard(message_thread_id)
        data: dict[str, Any] = {"chat_id": str(chat_id), "message_thread_id": str(thread_id)}
        if caption:
            data["caption"] = caption

        files_builder = None
        if file_id:
            data["photo"] = file_id
        elif photo_path is not None:
            def _open_photo() -> tuple[list[tuple[str, Any]], list[Any]]:
                fh = photo_path.open("rb")
                return [("photo", (photo_path.name, fh, "application/octet-stream"))], [fh]
            files_builder = _open_photo
        else:
            raise ValueError("Either photo_path or file_id is required.")

        msg = self._call("sendPhoto", data=data, files_builder=files_builder, is_mutating_upload=True)
        fid, funiq = extract_file_ids(msg)
        return TelegramUploadedFile(message_id=int(msg["message_id"]), file_id=fid, file_unique_id=funiq)

    def send_document(
        self,
        *,
        chat_id: int,
        message_thread_id: int,
        file_path: Path | None = None,
        file_id: str | None = None,
        caption: str | None = None,
    ) -> TelegramUploadedFile:
        self._enforce_chat_guard(chat_id)
        thread_id = self._enforce_thread_guard(message_thread_id)
        data: dict[str, Any] = {"chat_id": str(chat_id), "message_thread_id": str(thread_id)}
        if caption:
            data["caption"] = caption

        files_builder = None
        if file_id:
            data["document"] = file_id
        elif file_path is not None:
            def _open_doc() -> tuple[list[tuple[str, Any]], list[Any]]:
                fh = file_path.open("rb")
                return [("document", (file_path.name, fh, "application/octet-stream"))], [fh]
            files_builder = _open_doc
        else:
            raise ValueError("Either file_path or file_id is required.")

        msg = self._call("sendDocument", data=data, files_builder=files_builder, is_mutating_upload=True)
        fid, funiq = extract_file_ids(msg)
        return TelegramUploadedFile(message_id=int(msg["message_id"]), file_id=fid, file_unique_id=funiq)

    def send_video(
        self,
        *,
        chat_id: int,
        message_thread_id: int,
        video_path: Path | None = None,
        file_id: str | None = None,
        caption: str | None = None,
        width: int | None = None,
        height: int | None = None,
        duration: int | None = None,
        supports_streaming: bool = True,
    ) -> TelegramUploadedFile:
        self._enforce_chat_guard(chat_id)
        thread_id = self._enforce_thread_guard(message_thread_id)
        data: dict[str, Any] = {
            "chat_id": str(chat_id),
            "message_thread_id": str(thread_id),
            "supports_streaming": "true" if supports_streaming else "false",
        }
        if caption:
            data["caption"] = caption
        if width:
            data["width"] = str(int(width))
        if height:
            data["height"] = str(int(height))
        if duration is not None:
            data["duration"] = str(max(1, int(round(duration))))

        files_builder = None
        if file_id:
            data["video"] = file_id
        elif video_path is not None:
            def _open_video() -> tuple[list[tuple[str, Any]], list[Any]]:
                fh = video_path.open("rb")
                return [("video", (video_path.name, fh, "video/mp4"))], [fh]
            files_builder = _open_video
        else:
            raise ValueError("Either video_path or file_id is required.")

        msg = self._call("sendVideo", data=data, files_builder=files_builder, is_mutating_upload=True)
        fid, funiq = extract_file_ids(msg)
        return TelegramUploadedFile(message_id=int(msg["message_id"]), file_id=fid, file_unique_id=funiq)

    def send_media_group(
        self,
        *,
        chat_id: int,
        message_thread_id: int,
        items: list[MediaGroupUploadItem],
    ) -> list[TelegramUploadedFile]:
        """Upload a mixed photo/video album (2–10 items) in exact order."""
        self._enforce_chat_guard(chat_id)
        thread_id = self._enforce_thread_guard(message_thread_id)
        if not (TELEGRAM_MIN_MEDIA_GROUP_ITEMS <= len(items) <= TELEGRAM_MAX_MEDIA_GROUP_ITEMS):
            raise ValueError(
                f"sendMediaGroup requires {TELEGRAM_MIN_MEDIA_GROUP_ITEMS}-{TELEGRAM_MAX_MEDIA_GROUP_ITEMS} items, got {len(items)}."
            )

        media_descriptors: list[dict[str, Any]] = []
        attach_specs: list[tuple[str, Path, str]] = []

        for idx, item in enumerate(items):
            desc: dict[str, Any] = {"type": "video" if item.media_type == "video" else "photo"}
            if item.file_id:
                desc["media"] = item.file_id
            elif item.file_path is not None:
                attach_name = f"file_{idx}"
                desc["media"] = f"attach://{attach_name}"
                mime = "video/mp4" if item.media_type == "video" else "application/octet-stream"
                attach_specs.append((attach_name, item.file_path, mime))
            else:
                raise ValueError(f"MediaGroupUploadItem[{idx}] missing both file_path and file_id.")

            if item.caption:
                desc["caption"] = item.caption
            if item.media_type == "video":
                desc["supports_streaming"] = bool(item.supports_streaming)
                if item.width:
                    desc["width"] = int(item.width)
                if item.height:
                    desc["height"] = int(item.height)
                if item.duration is not None:
                    desc["duration"] = max(1, int(round(item.duration)))

            media_descriptors.append(desc)

        data = {
            "chat_id": str(chat_id),
            "message_thread_id": str(thread_id),
            "media": json.dumps(media_descriptors, ensure_ascii=False),
        }

        files_builder = None
        if attach_specs:
            def _open_all() -> tuple[list[tuple[str, Any]], list[Any]]:
                files_list: list[tuple[str, Any]] = []
                handles: list[Any] = []
                for field_name, fpath, mime in attach_specs:
                    fh = fpath.open("rb")
                    handles.append(fh)
                    files_list.append((field_name, (fpath.name, fh, mime)))
                return files_list, handles
            files_builder = _open_all

        messages = self._call(
            "sendMediaGroup",
            data=data,
            files_builder=files_builder,
            is_mutating_upload=True,
        )
        uploaded: list[TelegramUploadedFile] = []
        for msg in messages:
            fid, funiq = extract_file_ids(msg)
            uploaded.append(
                TelegramUploadedFile(
                    message_id=int(msg["message_id"]),
                    file_id=fid,
                    file_unique_id=funiq,
                    media_group_id=str(msg.get("media_group_id")) if msg.get("media_group_id") else None,
                )
            )
        return uploaded


def _safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return response.text


def _extract_retry_after(payload: Any) -> float | None:
    if isinstance(payload, dict):
        params = payload.get("parameters")
        if isinstance(params, dict) and isinstance(params.get("retry_after"), (int, float)):
            return float(params["retry_after"])
    return None
