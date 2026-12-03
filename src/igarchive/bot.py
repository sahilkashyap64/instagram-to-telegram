"""Live on-demand Instagram-to-Telegram saving bot (`python -m igarchive bot`).

Supports both single-user mode and allowlisted multi-friend mode, where each approved
friend binds their own private Telegram forum supergroup via `/bind` with strictly
isolated collections, topics, search, and upload queues.
"""

from __future__ import annotations

import logging
import secrets
import signal
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol

from igarchive.config import DEFAULT_DERIVATIVES_DIR, ArchiveConfig
from igarchive.credentials import redact_secret
from igarchive.db import ArchiveDB, BotJobRow, BotUserRow
from igarchive.downloader import DownloadError
from igarchive.importer import scan_single_collection
from igarchive.migrator import build_plan, ensure_collection_topic, execute_migration
from igarchive.models import ScanSummary
from igarchive.telegram import (
    TelegramAPIError,
    TelegramAuthError,
    TelegramClient,
    TelegramDestinationError,
    TelegramWebhookConflictError,
    build_telegram_message_link,
)
from igarchive.urls import ParsedInstagramURL, extract_instagram_urls, has_any_url

log = logging.getLogger("igarchive.bot")

INBOX_COLLECTION_NAME = "Inbox"


class PostDownloaderProtocol(Protocol):
    def download_post(self, parsed_url: ParsedInstagramURL, collection_slug: str) -> Path: ...


class ArchiveBot:
    """Private allowlisted Telegram bot supporting Workflows A (topic), B (DM), and C (Inbox)."""

    def __init__(
        self,
        *,
        db: ArchiveDB,
        config: ArchiveConfig,
        client: TelegramClient,
        downloader: PostDownloaderProtocol,
        extra_allowed_user_ids: list[int] | None = None,
        derivatives_dir: Path = DEFAULT_DERIVATIVES_DIR,
        as_document: bool = False,
        compress_oversized: bool = False,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if config.chat_id is None or config.owner_user_id is None:
            raise TelegramDestinationError(
                "Both private archive chat_id and owner_user_id must be configured. Run `python -m igarchive setup`."
            )
        self.db = db
        self.config = config
        self.client = client
        self.downloader = downloader
        self.derivatives_dir = derivatives_dir
        self.as_document = as_document
        self.compress_oversized = compress_oversized
        self._sleep = sleep_fn
        self._stop_requested = False

        # Per-user DM state: user_id -> pending job_id waiting for a new collection name
        self._awaiting_new_collection: dict[int, int] = {}

        # Bootstrap primary owner & any CLI/env allowlisted friends in SQLite
        self.db.upsert_bot_user(
            int(config.owner_user_id),
            role="owner",
            chat_id=int(config.chat_id),
            chat_title=config.chat_title,
            enabled=True,
        )
        for uid in extra_allowed_user_ids or []:
            if int(uid) != int(config.owner_user_id):
                self.db.upsert_bot_user(int(uid), role="friend", enabled=True)

        self._sync_client_allowlists()

    @property
    def archive_chat_id(self) -> int:
        assert self.config.chat_id is not None
        return int(self.config.chat_id)

    @property
    def owner_user_id(self) -> int:
        assert self.config.owner_user_id is not None
        return int(self.config.owner_user_id)

    def _sync_client_allowlists(self) -> None:
        """Keep TelegramClient reply/destination allowlists strictly aligned with enabled DB users."""
        for user in self.db.list_bot_users(enabled_only=True):
            self.client.allow_reply_chat(user.user_id)
            if user.chat_id is not None:
                self.client.allow_destination_chat(user.chat_id)

    def _is_primary_owner(self, user: BotUserRow) -> bool:
        return int(user.user_id) == self.owner_user_id

    def _user_collection_owns(self, user: BotUserRow, col_owner_id: int | None) -> bool:
        if self._is_primary_owner(user):
            return col_owner_id in {None, user.user_id}
        return col_owner_id == user.user_id

    def _user_job_owns(self, user: BotUserRow, job_owner_id: int | None) -> bool:
        if self._is_primary_owner(user):
            return job_owner_id in {None, user.user_id}
        return job_owner_id == user.user_id

    def request_stop(self) -> None:
        self._stop_requested = True

    def startup_recover(self) -> dict[str, int]:
        """Recover interrupted persistent jobs safely on startup."""
        recovered = self.db.recover_interrupted_jobs()
        if recovered["reset_to_pending"] or recovered["marked_manual_verification"]:
            log.info("Recovered interrupted bot jobs: %s", recovered)
        return recovered

    # --- Security allowlist ---

    def _resolve_authorized_user(
        self,
        user_id: int | None,
        chat_id: int | None,
        text: str = "",
    ) -> tuple[BotUserRow | None, bool]:
        """Return (user, is_bind_attempt) or (None, False) if unauthorized."""
        if user_id is None or chat_id is None:
            return None, False
        user = self.db.get_bot_user(int(user_id))
        if not user or not user.enabled:
            return None, False

        # DM or user's own bound private forum group
        if int(chat_id) == user.user_id:
            return user, False
        if user.chat_id is not None and int(chat_id) == int(user.chat_id):
            return user, False

        # Allow a one-time `/bind_ig_<hex>` message inside a newly created private group
        if user.pending_bind_code and text:
            first_tok = text.strip().split()[0].split("@", 1)[0].lower()
            if first_tok == user.pending_bind_code.lower():
                return user, True

        return None, False

    # --- Long-polling loop ---

    def run_forever(self, *, poll_timeout: int = 20, max_loops: int | None = None) -> None:
        """Verify primary destination, recover interrupted jobs, and poll Telegram updates gracefully."""
        self.client.verify_private_forum_destination(self.archive_chat_id, bot_id=self.config.bot_id)
        self.startup_recover()

        def _handle_signal(signum, frame) -> None:  # noqa: ARG001
            self.request_stop()

        old_sigint = signal.getsignal(signal.SIGINT)
        old_sigterm = signal.getsignal(signal.SIGTERM)
        try:
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)
        except ValueError:
            pass

        offset: int | None = None
        loops = 0
        try:
            while not self._stop_requested:
                if max_loops is not None and loops >= max_loops:
                    break
                loops += 1

                self.process_pending_jobs()

                try:
                    updates = self.client.get_updates(offset=offset, timeout=poll_timeout)
                except (TelegramWebhookConflictError, TelegramAuthError, TelegramDestinationError):
                    raise
                except TelegramAPIError as exc:
                    log.warning("Transient getUpdates error: %s", redact_secret(str(exc)))
                    self._sleep(3.0)
                    continue

                for upd in updates:
                    offset = max(offset or 0, int(upd.get("update_id", 0)) + 1)
                    try:
                        self.handle_update(upd)
                    except (TelegramAuthError, TelegramDestinationError):
                        raise
                    except Exception as exc:  # noqa: BLE001
                        log.exception("Unhandled error processing update: %s", redact_secret(str(exc)))

                self.process_pending_jobs()
        finally:
            try:
                signal.signal(signal.SIGINT, old_sigint)
                signal.signal(signal.SIGTERM, old_sigterm)
            except ValueError:
                pass

    # --- Update dispatcher ---

    def handle_update(self, update: dict[str, Any]) -> bool:
        """Handle a single Telegram Update. Returns False if unauthorized/ignored."""
        if "callback_query" in update and isinstance(update["callback_query"], dict):
            return self._handle_callback_query(update["callback_query"])
        if "message" in update and isinstance(update["message"], dict):
            return self._handle_message(update["message"])
        return False

    def _handle_message(self, message: dict[str, Any]) -> bool:
        sender = message.get("from") or {}
        chat = message.get("chat") or {}
        user_id = int(sender["id"]) if "id" in sender else None
        chat_id = int(chat["id"]) if "id" in chat else None
        text = str(message.get("text") or message.get("caption") or "").strip()

        user, is_bind_attempt = self._resolve_authorized_user(user_id, chat_id, text)
        if user is None or chat_id is None:
            log.warning("Rejected unauthorized message from user_id=%s chat_id=%s", user_id, chat_id)
            return False

        # Capture sender username opportunistically
        if sender.get("username") and sender.get("username") != user.username:
            self.db.upsert_bot_user(user.user_id, role=user.role, username=str(sender["username"]), enabled=True)

        message_id = int(message["message_id"]) if "message_id" in message else None
        thread_id = int(message["message_thread_id"]) if "message_thread_id" in message else None
        if not text:
            return True

        # Handle one-time group binding command from a newly added friend
        if is_bind_attempt:
            return self._complete_user_group_bind(user=user, candidate_chat_id=chat_id, thread_id=thread_id)

        if text.startswith("/"):
            return self._handle_command(
                user=user,
                chat_id=chat_id,
                message_id=message_id,
                thread_id=thread_id,
                text=text,
            )

        # If awaiting a new collection name in DM after clicking "New collection"
        if chat_id == user.user_id and user.user_id in self._awaiting_new_collection:
            if not has_any_url(text):
                job_id = self._awaiting_new_collection.pop(user.user_id)
                return self._create_collection_and_assign_job(
                    user=user,
                    reply_to_message_id=message_id,
                    collection_name=text,
                    job_id=job_id,
                )

        parsed_urls = extract_instagram_urls(text)
        if not parsed_urls:
            if has_any_url(text):
                self.client.send_bot_reply(
                    chat_id=chat_id,
                    message_thread_id=thread_id if chat_id != user.user_id else None,
                    reply_to_message_id=message_id,
                    text=(
                        "Unsupported or invalid URL. Only direct Instagram post/Reel URLs "
                        "(instagram.com/p/... or instagram.com/reel/...) are accepted."
                    ),
                )
            elif chat_id == user.user_id:
                self.client.send_bot_reply(
                    chat_id=chat_id,
                    reply_to_message_id=message_id,
                    text="Send an Instagram post/Reel URL to archive it, or type /help for commands.",
                )
            return True

        if user.chat_id is None:
            self.client.send_bot_reply(
                chat_id=user.user_id,
                reply_to_message_id=message_id,
                text="You haven't bound your private Telegram archive group yet. Send /bind here in DM first.",
            )
            return True

        for parsed in parsed_urls:
            if chat_id == user.chat_id:
                self._handle_group_url(
                    user=user,
                    parsed=parsed,
                    source_message_id=message_id,
                    thread_id=thread_id,
                )
            else:
                self._handle_dm_url(user=user, parsed=parsed, source_message_id=message_id)

        return True

    def _complete_user_group_bind(
        self,
        *,
        user: BotUserRow,
        candidate_chat_id: int,
        thread_id: int | None,
    ) -> bool:
        """Verify candidate private forum supergroup and bind it exclusively to `user`."""
        existing_owner = self.db.get_bot_user_by_chat_id(candidate_chat_id)
        if existing_owner and existing_owner.user_id != user.user_id:
            self.client.send_bot_reply(
                chat_id=user.user_id,
                text="That group is already bound to another user. Please create your own private Telegram group.",
            )
            return True

        try:
            verified = self.client.verify_private_forum_destination(
                candidate_chat_id,
                bot_id=self.config.bot_id,
                enforce_allowlist=False,
            )
        except (TelegramDestinationError, TelegramAuthError, TelegramAPIError) as exc:
            self.client.send_bot_reply(
                chat_id=user.user_id,
                text=f"Could not bind group: {exc}",
            )
            return True

        title = str(verified["chat"].get("title") or "(Private Archive)")
        self.db.bind_user_chat(user.user_id, candidate_chat_id, title)
        self.client.allow_destination_chat(candidate_chat_id)
        self.client.send_bot_reply(
            chat_id=user.user_id,
            text=(
                f"Bound your private archive group: '{title}' (chat_id={candidate_chat_id}).\n"
                "You can now send Instagram links to me here in DM or share them directly into Topics inside your group!"
            ),
        )
        # Also confirm inside the group if posted in a non-General topic
        if thread_id and thread_id > 1:
            self.client.send_bot_reply(
                chat_id=candidate_chat_id,
                message_thread_id=thread_id,
                text=f"Group '{title}' bound cleanly.",
            )
        return True

    # --- Commands ---

    def _handle_command(
        self,
        *,
        user: BotUserRow,
        chat_id: int,
        message_id: int | None,
        thread_id: int | None,
        text: str,
    ) -> bool:
        parts = text.split(maxsplit=1)
        cmd = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        reply_thread = thread_id if chat_id != user.user_id else None
        include_legacy = self._is_primary_owner(user)

        if cmd in {"/start", "/help"}:
            owner_extra = (
                "\n\nOwner admin commands:\n"
                "/addfriend <user_id> — Allowlist a friend\n"
                "/removefriend <user_id> — Revoke a friend's access\n"
                "/friends — List allowlisted users & bound groups"
                if user.role == "owner"
                else ""
            )
            bind_hint = (
                "\nFirst time? Run /bind here in DM to link your private Telegram forum group.\n"
                if user.chat_id is None
                else ""
            )
            self.client.send_bot_reply(
                chat_id=chat_id,
                message_thread_id=reply_thread,
                reply_to_message_id=message_id,
                text=(
                    "Instagram Private Archive Bot\n"
                    f"{bind_hint}\n"
                    "Ways to archive:\n"
                    "• Share an Instagram link directly into any collection Topic in your private archive group.\n"
                    "• Send an Instagram link here in DM and pick a collection (or Inbox).\n\n"
                    "Commands:\n"
                    "/bind — Bind your own private Telegram forum supergroup\n"
                    "/collections — List your collections & mapped topics\n"
                    "/newcollection <name> — Create a new collection + Telegram topic\n"
                    "/recent — Your recently archived posts\n"
                    "/search <query> — Search your captions, creators & shortcodes\n"
                    "/status — Your queue & archive status\n"
                    "/retry — Retry your eligible failed jobs\n"
                    "/cancel [job_id] — Cancel a pending job\n"
                    "/help — Show this help"
                    f"{owner_extra}"
                ),
            )
            return True

        # --- Owner-only multi-friend management commands ---
        if cmd == "/addfriend":
            if user.role != "owner":
                self.client.send_bot_reply(
                    chat_id=chat_id,
                    message_thread_id=reply_thread,
                    reply_to_message_id=message_id,
                    text="Only the bot owner can manage allowlisted friends.",
                )
                return True
            try:
                friend_id = int(arg)
            except ValueError:
                self.client.send_bot_reply(
                    chat_id=chat_id,
                    message_thread_id=reply_thread,
                    reply_to_message_id=message_id,
                    text="Usage: /addfriend <numeric_telegram_user_id>",
                )
                return True
            if friend_id == self.owner_user_id:
                self.client.send_bot_reply(
                    chat_id=chat_id,
                    message_thread_id=reply_thread,
                    reply_to_message_id=message_id,
                    text="You are already the bot owner.",
                )
                return True
            self.db.upsert_bot_user(friend_id, role="friend", enabled=True)
            self.client.allow_reply_chat(friend_id)
            self.client.send_bot_reply(
                chat_id=chat_id,
                message_thread_id=reply_thread,
                reply_to_message_id=message_id,
                text=(
                    f"Allowlisted friend user_id={friend_id}.\n"
                    "Tell them to DM this bot `/bind` to link their own private Telegram forum group."
                ),
            )
            return True

        if cmd == "/removefriend":
            if user.role != "owner":
                self.client.send_bot_reply(
                    chat_id=chat_id,
                    message_thread_id=reply_thread,
                    reply_to_message_id=message_id,
                    text="Only the bot owner can manage allowlisted friends.",
                )
                return True
            try:
                friend_id = int(arg)
            except ValueError:
                self.client.send_bot_reply(
                    chat_id=chat_id,
                    message_thread_id=reply_thread,
                    reply_to_message_id=message_id,
                    text="Usage: /removefriend <numeric_telegram_user_id>",
                )
                return True
            removed = self.db.disable_bot_user(friend_id)
            self.client.send_bot_reply(
                chat_id=chat_id,
                message_thread_id=reply_thread,
                reply_to_message_id=message_id,
                text=(
                    f"Revoked access for user_id={friend_id}."
                    if removed
                    else f"User {friend_id} was not found as a friend (or is the owner)."
                ),
            )
            return True

        if cmd == "/friends":
            if user.role != "owner":
                self.client.send_bot_reply(
                    chat_id=chat_id,
                    message_thread_id=reply_thread,
                    reply_to_message_id=message_id,
                    text="Only the bot owner can list allowlisted users.",
                )
                return True
            users = self.db.list_bot_users(enabled_only=True)
            lines = ["Allowlisted users:"]
            for u in users:
                handle = f"@{u.username}" if u.username else f"id={u.user_id}"
                grp = f"'{u.chat_title}' ({u.chat_id})" if u.chat_id else "not bound yet"
                lines.append(f"• [{u.role}] {handle} ({u.user_id}) — group: {grp}")
            self.client.send_bot_reply(
                chat_id=chat_id,
                message_thread_id=reply_thread,
                reply_to_message_id=message_id,
                text="\n".join(lines),
            )
            return True

        # --- Self-service group binding for any allowlisted user ---
        if cmd == "/bind":
            bind_code = f"/bind_ig_{secrets.token_hex(4)}"
            self.db.set_user_bind_code(user.user_id, bind_code)
            bot_handle = f"@{self.config.bot_username}" if self.config.bot_username else "this bot"
            self.client.send_bot_reply(
                chat_id=user.user_id,
                text=(
                    "Bind your private Telegram archive group:\n\n"
                    "1. Create a NEW PRIVATE group (no public @username).\n"
                    "2. Open Group Info → Edit → Topics → enable Topics.\n"
                    f"3. Add {bot_handle} and promote it to Administrator with Manage Topics enabled.\n"
                    f"4. Send this exact one-time command inside your private group:\n\n"
                    f"{bind_code}"
                ),
            )
            return True

        # Commands below require a bound private group
        if user.chat_id is None:
            self.client.send_bot_reply(
                chat_id=user.user_id,
                reply_to_message_id=message_id,
                text="Please bind your private Telegram forum group first using /bind.",
            )
            return True

        user_chat_id = int(user.chat_id)

        if cmd == "/collections":
            cols = self.db.list_collections(owner_user_id=user.user_id, include_legacy_null=include_legacy)
            if not cols:
                msg = "No collections yet. Create one with /newcollection <name>."
            else:
                lines = ["Your collections:"]
                for col in cols:
                    topic = self.db.get_topic(user_chat_id, col.id)
                    posts = self.db.get_collection_posts(col.id)
                    t_info = f"topic #{topic.message_thread_id}" if topic else "topic pending"
                    lines.append(f"• {col.name} ({len(posts)} posts, {t_info})")
                msg = "\n".join(lines)
            self.client.send_bot_reply(
                chat_id=chat_id, message_thread_id=reply_thread, reply_to_message_id=message_id, text=msg
            )
            return True

        if cmd == "/newcollection":
            if not arg:
                self.client.send_bot_reply(
                    chat_id=chat_id,
                    message_thread_id=reply_thread,
                    reply_to_message_id=message_id,
                    text="Usage: /newcollection <Collection Name>",
                )
                return True
            col = self.db.create_or_get_collection(
                arg,
                owner_user_id=user.user_id,
                include_legacy_null=include_legacy,
            )
            tid = ensure_collection_topic(
                db=self.db, client=self.client, chat_id=user_chat_id, collection=col
            )
            self.client.send_bot_reply(
                chat_id=chat_id,
                message_thread_id=reply_thread,
                reply_to_message_id=message_id,
                text=f"Collection '{col.name}' is ready (Telegram topic thread_id={tid}).",
            )
            return True

        if cmd == "/recent":
            items = self.db.list_recent_archived(user_chat_id, limit=10)
            if not items:
                msg = "No archived posts yet."
            else:
                lines = ["Recently archived posts:"]
                for item in items:
                    creator = f"@{item['creator_username']}" if item.get("creator_username") else item["canonical_post_key"]
                    link = (
                        build_telegram_message_link(
                            user_chat_id, item["message_thread_id"], item["message_id"]
                        )
                        if item.get("message_id")
                        else ""
                    )
                    lines.append(f"• [{item['collection_name']}] {creator} — {link}")
                msg = "\n".join(lines)
            self.client.send_bot_reply(
                chat_id=chat_id, message_thread_id=reply_thread, reply_to_message_id=message_id, text=msg
            )
            return True

        if cmd == "/search":
            if not arg:
                self.client.send_bot_reply(
                    chat_id=chat_id,
                    message_thread_id=reply_thread,
                    reply_to_message_id=message_id,
                    text="Usage: /search <keyword or @creator>",
                )
                return True
            matches = self.db.search_posts(
                user_chat_id,
                arg,
                limit=10,
                owner_user_id=user.user_id,
                include_legacy_null=include_legacy,
            )
            if not matches:
                msg = f"No archived posts matching '{arg}'."
            else:
                lines = [f"Search results for '{arg}':"]
                for m in matches:
                    creator = f"@{m['creator_username']}" if m.get("creator_username") else m["canonical_post_key"]
                    preview = (m.get("caption") or "").replace("\n", " ").strip()[:60]
                    link = (
                        build_telegram_message_link(user_chat_id, m["message_thread_id"], m["message_id"])
                        if m.get("message_id")
                        else "(not uploaded yet)"
                    )
                    lines.append(f"• [{m['collection_name']}] {creator}: {preview} {link}".strip())
                msg = "\n".join(lines)
            self.client.send_bot_reply(
                chat_id=chat_id, message_thread_id=reply_thread, reply_to_message_id=message_id, text=msg
            )
            return True

        if cmd == "/status":
            job_counts = self.db.get_bot_job_counts(owner_user_id=user.user_id)
            up_counts = self.db.get_upload_counts(chat_id=user_chat_id)
            lines = [
                f"Archive & Queue Status ({user.chat_title or user_chat_id}):",
                f"• Archived media assets: {up_counts['completed']} (failed={up_counts['failed']}, uncertain={up_counts['uncertain']})",
                f"• Bot jobs: pending={job_counts.get('pending', 0)}, awaiting_collection={job_counts.get('awaiting_collection', 0)}, "
                f"downloading={job_counts.get('downloading', 0)}, uploading={job_counts.get('uploading', 0)}, "
                f"archived={job_counts.get('archived', 0)}, failed={job_counts.get('failed', 0)}, "
                f"manual_verify={job_counts.get('needs_manual_verification', 0)}",
            ]
            self.client.send_bot_reply(
                chat_id=chat_id,
                message_thread_id=reply_thread,
                reply_to_message_id=message_id,
                text="\n".join(lines),
            )
            return True

        if cmd == "/retry":
            count = self.db.retry_failed_bot_jobs(owner_user_id=user.user_id)
            self.client.send_bot_reply(
                chat_id=chat_id,
                message_thread_id=reply_thread,
                reply_to_message_id=message_id,
                text=(
                    f"Re-queued {count} failed job(s) for retry."
                    if count
                    else "No eligible failed jobs to retry (items marked needs_manual_verification are not auto-retried)."
                ),
            )
            return True

        if cmd == "/cancel":
            job_id: int | None = None
            if arg:
                try:
                    job_id = int(arg)
                except ValueError:
                    self.client.send_bot_reply(
                        chat_id=chat_id,
                        message_thread_id=reply_thread,
                        reply_to_message_id=message_id,
                        text="Usage: /cancel [numeric_job_id]",
                    )
                    return True
            cancelled = self.db.cancel_bot_job(job_id, owner_user_id=user.user_id)
            if cancelled:
                if self._awaiting_new_collection.get(user.user_id) == cancelled.id:
                    self._awaiting_new_collection.pop(user.user_id, None)
                msg = f"Cancelled job #{cancelled.id} ({cancelled.canonical_post_key})."
            else:
                msg = "No pending or awaiting job found to cancel."
            self.client.send_bot_reply(
                chat_id=chat_id, message_thread_id=reply_thread, reply_to_message_id=message_id, text=msg
            )
            return True

        self.client.send_bot_reply(
            chat_id=chat_id,
            message_thread_id=reply_thread,
            reply_to_message_id=message_id,
            text=f"Unknown command '{cmd}'. Send /help to see available commands.",
        )
        return True

    # --- Workflows A, B, C ---

    def _handle_group_url(
        self,
        *,
        user: BotUserRow,
        parsed: ParsedInstagramURL,
        source_message_id: int | None,
        thread_id: int | None,
    ) -> None:
        """Workflow A (topic direct save) & Workflow C (Inbox topic quick save)."""
        assert user.chat_id is not None
        user_chat_id = int(user.chat_id)

        if thread_id is None or thread_id <= 1:
            self.client.send_bot_reply(
                chat_id=user.user_id,
                text=(
                    f"Received {parsed.canonical_url} in General. Archive media is never sent to General.\n"
                    "Share links inside a collection Topic or send them directly to me here in DM."
                ),
            )
            return

        topic = self.db.get_topic_by_thread_id(user_chat_id, thread_id)
        if not topic:
            self.client.send_bot_reply(
                chat_id=user_chat_id,
                message_thread_id=thread_id,
                reply_to_message_id=source_message_id,
                text=(
                    f"This topic (thread_id={thread_id}) is not mapped to an archive collection yet.\n"
                    "Create collections via /newcollection <Name> so the bot tracks their Topic ID automatically."
                ),
            )
            return

        col = self.db.get_collection_by_id(topic.collection_id)
        assert col is not None

        archived_in = self.db.find_archived_collections_for_post(user_chat_id, parsed.shortcode)
        if any(a["collection_id"] == col.id for a in archived_in):
            existing = next(a for a in archived_in if a["collection_id"] == col.id)
            link = build_telegram_message_link(
                user_chat_id, existing["message_thread_id"], existing["first_message_id"]
            )
            self.client.send_bot_reply(
                chat_id=user_chat_id,
                message_thread_id=thread_id,
                reply_to_message_id=source_message_id,
                text=f"Already archived in '{col.name}': {link}",
            )
            return

        job = self.db.enqueue_bot_job(
            owner_user_id=user.user_id,
            canonical_post_key=parsed.shortcode,
            canonical_url=parsed.canonical_url,
            source_chat_id=user_chat_id,
            source_message_id=source_message_id,
            source_thread_id=thread_id,
            target_collection_id=col.id,
            state="pending",
        )
        self.client.send_bot_reply(
            chat_id=user_chat_id,
            message_thread_id=thread_id,
            reply_to_message_id=source_message_id,
            text=f"Queued job #{job.id} for '{col.name}' ({parsed.shortcode})…",
        )

    def _handle_dm_url(
        self,
        *,
        user: BotUserRow,
        parsed: ParsedInstagramURL,
        source_message_id: int | None,
    ) -> None:
        """Workflow B: DM link -> show user's own collections via inline keyboard buttons."""
        assert user.chat_id is not None
        user_chat_id = int(user.chat_id)

        job = self.db.enqueue_bot_job(
            owner_user_id=user.user_id,
            canonical_post_key=parsed.shortcode,
            canonical_url=parsed.canonical_url,
            source_chat_id=user.user_id,
            source_message_id=source_message_id,
            target_collection_id=None,
            state="awaiting_collection",
        )

        archived_in = self.db.find_archived_collections_for_post(user_chat_id, parsed.shortcode)
        already_ids = {int(a["collection_id"]) for a in archived_in}

        header_lines = [f"Instagram post detected: {parsed.canonical_url}"]
        if archived_in:
            names = ", ".join(a["collection_name"] for a in archived_in)
            header_lines.append(
                f"Already archived in: {names}.\n"
                "Pick another collection below to also save it there (reuses stored Telegram file_id):"
            )
        else:
            header_lines.append("Choose a collection to archive this post into:")

        keyboard = self._build_collection_keyboard(
            user=user, job_id=job.id, exclude_collection_ids=already_ids
        )
        self.client.send_bot_reply(
            chat_id=user.user_id,
            reply_to_message_id=source_message_id,
            text="\n\n".join(header_lines),
            reply_markup={"inline_keyboard": keyboard},
        )

    def _build_collection_keyboard(
        self,
        *,
        user: BotUserRow,
        job_id: int,
        exclude_collection_ids: set[int] | None = None,
        action_prefix: str = "pick",
    ) -> list[list[dict[str, str]]]:
        excluded = exclude_collection_ids or set()
        include_legacy = self._is_primary_owner(user)
        cols = [
            c
            for c in self.db.list_collections(owner_user_id=user.user_id, include_legacy_null=include_legacy)
            if c.id not in excluded
        ]
        rows: list[list[dict[str, str]]] = []
        current_row: list[dict[str, str]] = []

        for col in cols[:30]:
            current_row.append(
                {"text": col.name[:32], "callback_data": f"{action_prefix}:{job_id}:{col.id}"}
            )
            if len(current_row) == 2:
                rows.append(current_row)
                current_row = []
        if current_row:
            rows.append(current_row)

        if action_prefix == "pick":
            inbox = self.db.get_collection(
                INBOX_COLLECTION_NAME,
                owner_user_id=user.user_id,
                include_legacy_null=include_legacy,
            )
            if not inbox or inbox.id not in excluded:
                rows.append(
                    [
                        {"text": "📥 Save to Inbox", "callback_data": f"inbox:{job_id}"},
                        {"text": "➕ New collection", "callback_data": f"newcol:{job_id}"},
                    ]
                )
            else:
                rows.append([{"text": "➕ New collection", "callback_data": f"newcol:{job_id}"}])
            rows.append([{"text": "✖ Cancel", "callback_data": f"cancel:{job_id}"}])
        return rows

    # --- Inline keyboard callback handling ---

    def _handle_callback_query(self, cb: dict[str, Any]) -> bool:
        cb_id = str(cb.get("id") or "")
        sender = cb.get("from") or {}
        message = cb.get("message") or {}
        chat = message.get("chat") or {}
        user_id = int(sender["id"]) if "id" in sender else None
        chat_id = int(chat["id"]) if "id" in chat else None
        msg_id = int(message["message_id"]) if "message_id" in message else None

        user, _ = self._resolve_authorized_user(user_id, chat_id)
        if user is None or chat_id is None:
            log.warning("Rejected unauthorized callback_query from user_id=%s chat_id=%s", user_id, chat_id)
            return False

        if user.chat_id is None:
            self.client.answer_callback_query(cb_id, "Bind your private group first with /bind.")
            return True

        user_chat_id = int(user.chat_id)
        include_legacy = self._is_primary_owner(user)
        data = str(cb.get("data") or "").strip()
        parts = data.split(":")
        action = parts[0] if parts else ""

        if action == "pick" and len(parts) == 3:
            try:
                job_id, col_id = int(parts[1]), int(parts[2])
            except ValueError:
                self.client.answer_callback_query(cb_id, "Invalid selection.")
                return True
            job = self.db.get_bot_job(job_id)
            col = self.db.get_collection_by_id(col_id)
            if (
                not job
                or not col
                or not self._user_job_owns(user, job.owner_user_id)
                or not self._user_collection_owns(user, col.owner_user_id)
            ):
                self.client.answer_callback_query(cb_id, "Job or collection not found.")
                return True
            if job.state != "awaiting_collection":
                self.client.answer_callback_query(cb_id, f"Job #{job.id} is already {job.state}.")
                return True

            self.db.update_bot_job(job.id, target_collection_id=col.id, state="pending", clear_error=True)
            self.client.answer_callback_query(cb_id, f"Queued for {col.name}")
            if msg_id is not None:
                self.client.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=f"Queued job #{job.id} ({job.canonical_post_key}) for '{col.name}'…",
                )
            return True

        if action == "inbox" and len(parts) == 2:
            try:
                job_id = int(parts[1])
            except ValueError:
                self.client.answer_callback_query(cb_id, "Invalid job.")
                return True
            job = self.db.get_bot_job(job_id)
            if not job or not self._user_job_owns(user, job.owner_user_id) or job.state != "awaiting_collection":
                self.client.answer_callback_query(cb_id, "Job no longer awaiting selection.")
                return True
            inbox_col = self.db.create_or_get_collection(
                INBOX_COLLECTION_NAME,
                owner_user_id=user.user_id,
                include_legacy_null=include_legacy,
            )
            self.db.update_bot_job(job.id, target_collection_id=inbox_col.id, state="pending", clear_error=True)
            self.client.answer_callback_query(cb_id, "Queued for Inbox")
            if msg_id is not None:
                self.client.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=f"Queued job #{job.id} ({job.canonical_post_key}) for 'Inbox'…",
                )
            return True

        if action == "newcol" and len(parts) == 2:
            try:
                job_id = int(parts[1])
            except ValueError:
                self.client.answer_callback_query(cb_id, "Invalid job.")
                return True
            job = self.db.get_bot_job(job_id)
            if not job or not self._user_job_owns(user, job.owner_user_id) or job.state != "awaiting_collection":
                self.client.answer_callback_query(cb_id, "Job no longer awaiting selection.")
                return True
            self._awaiting_new_collection[user.user_id] = job.id
            self.client.answer_callback_query(cb_id, "Reply with the new collection name")
            self.client.send_bot_reply(
                chat_id=user.user_id,
                text=f"Send the name for the new collection (for job #{job.id} — {job.canonical_post_key}), or /cancel {job.id}.",
            )
            return True

        if action == "cancel" and len(parts) == 2:
            try:
                job_id = int(parts[1])
            except ValueError:
                self.client.answer_callback_query(cb_id, "Invalid job.")
                return True
            cancelled = self.db.cancel_bot_job(job_id, owner_user_id=user.user_id)
            self.client.answer_callback_query(cb_id, "Cancelled" if cancelled else "Cannot cancel")
            if cancelled and msg_id is not None:
                self.client.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=f"Cancelled job #{job_id}.",
                )
            return True

        # Workflow C: Organize an Inbox-archived post into another collection via file_id
        if action == "org" and len(parts) == 2:
            try:
                source_job_id = int(parts[1])
            except ValueError:
                self.client.answer_callback_query(cb_id, "Invalid job.")
                return True
            src_job = self.db.get_bot_job(source_job_id)
            if not src_job or not self._user_job_owns(user, src_job.owner_user_id):
                self.client.answer_callback_query(cb_id, "Original job not found.")
                return True
            already = {
                int(a["collection_id"])
                for a in self.db.find_archived_collections_for_post(user_chat_id, src_job.canonical_post_key)
            }
            kb = self._build_collection_keyboard(
                user=user, job_id=source_job_id, exclude_collection_ids=already, action_prefix="orgpick"
            )
            self.client.answer_callback_query(cb_id, "Pick destination collection")
            self.client.send_bot_reply(
                chat_id=user.user_id,
                text=f"Copy {src_job.canonical_post_key} from Inbox into which collection?",
                reply_markup={"inline_keyboard": kb} if kb else None,
            )
            return True

        if action == "orgpick" and len(parts) == 3:
            try:
                src_job_id, target_col_id = int(parts[1]), int(parts[2])
            except ValueError:
                self.client.answer_callback_query(cb_id, "Invalid selection.")
                return True
            src_job = self.db.get_bot_job(src_job_id)
            target_col = self.db.get_collection_by_id(target_col_id)
            if (
                not src_job
                or not target_col
                or not self._user_job_owns(user, src_job.owner_user_id)
                or not self._user_collection_owns(user, target_col.owner_user_id)
            ):
                self.client.answer_callback_query(cb_id, "Not found.")
                return True

            copy_job = self.db.enqueue_bot_job(
                owner_user_id=user.user_id,
                canonical_post_key=src_job.canonical_post_key,
                canonical_url=src_job.canonical_url,
                source_chat_id=user.user_id,
                target_collection_id=target_col.id,
                state="pending",
            )
            self.client.answer_callback_query(cb_id, f"Copying to {target_col.name}…")
            ok_msg_link = self._execute_single_job(copy_job, inbox_origin_job=src_job)
            if ok_msg_link and msg_id is not None:
                self.client.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=f"Copied {src_job.canonical_post_key} to '{target_col.name}': {ok_msg_link}",
                )
            return True

        if action == "delinbox" and len(parts) == 2:
            try:
                src_job_id = int(parts[1])
            except ValueError:
                self.client.answer_callback_query(cb_id, "Invalid request.")
                return True
            src_job = self.db.get_bot_job(src_job_id)
            if (
                not src_job
                or not self._user_job_owns(user, src_job.owner_user_id)
                or not src_job.archived_message_id
            ):
                self.client.answer_callback_query(cb_id, "Inbox message unavailable.")
                return True
            archived_cols = self.db.find_archived_collections_for_post(
                user_chat_id, src_job.canonical_post_key
            )
            non_inbox = [a for a in archived_cols if a["collection_name"].lower() != INBOX_COLLECTION_NAME.lower()]
            if not non_inbox:
                self.client.answer_callback_query(cb_id, "Copy to another collection first before removing Inbox entry.")
                return True
            try:
                self.client.delete_message(
                    chat_id=user_chat_id, message_id=src_job.archived_message_id
                )
                self.client.answer_callback_query(cb_id, "Removed Inbox copy.")
                if msg_id is not None:
                    self.client.edit_message_text(
                        chat_id=chat_id,
                        message_id=msg_id,
                        text=f"Removed Inbox copy of {src_job.canonical_post_key} (archived safely in {', '.join(a['collection_name'] for a in non_inbox)}).",
                    )
            except TelegramAPIError as exc:
                self.client.answer_callback_query(cb_id, f"Could not delete: {exc}")
            return True

        self.client.answer_callback_query(cb_id, "Unrecognized action.")
        return True

    def _create_collection_and_assign_job(
        self,
        *,
        user: BotUserRow,
        reply_to_message_id: int | None,
        collection_name: str,
        job_id: int,
    ) -> bool:
        job = self.db.get_bot_job(job_id)
        if not job or not self._user_job_owns(user, job.owner_user_id) or job.state != "awaiting_collection":
            return True
        if user.chat_id is None:
            return True
        col = self.db.create_or_get_collection(
            collection_name,
            owner_user_id=user.user_id,
            include_legacy_null=self._is_primary_owner(user),
        )
        ensure_collection_topic(db=self.db, client=self.client, chat_id=int(user.chat_id), collection=col)
        self.db.update_bot_job(job.id, target_collection_id=col.id, state="pending", clear_error=True)
        self.client.send_bot_reply(
            chat_id=user.user_id,
            reply_to_message_id=reply_to_message_id,
            text=f"Created collection '{col.name}' and queued job #{job.id} ({job.canonical_post_key})…",
        )
        return True

    # --- Persistent Job Queue Worker ---

    def process_pending_jobs(self) -> int:
        """Process all currently `pending` jobs sequentially."""
        pending = self.db.list_bot_jobs(state="pending", limit=20)
        processed = 0
        for job in pending:
            if self._stop_requested:
                break
            self._execute_single_job(job)
            processed += 1
        return processed

    def _execute_single_job(
        self,
        job: BotJobRow,
        *,
        inbox_origin_job: BotJobRow | None = None,
    ) -> str | None:
        if job.target_collection_id is None:
            self.db.update_bot_job(job.id, state="awaiting_collection")
            return None

        col = self.db.get_collection_by_id(job.target_collection_id)
        if not col:
            self.db.update_bot_job(job.id, state="failed", error_message="Target collection no longer exists.")
            return None

        job_owner_id = job.owner_user_id if job.owner_user_id is not None else self.owner_user_id
        user = self.db.get_bot_user(job_owner_id)
        if not user or not user.enabled or user.chat_id is None:
            self.db.update_bot_job(job.id, state="failed", error_message="User is disabled or has no bound private group.")
            return None

        target_chat_id = int(user.chat_id)
        reply_chat = job.source_chat_id
        reply_thread = job.source_thread_id if reply_chat == target_chat_id else None
        user_cfg = replace(
            self.config,
            chat_id=target_chat_id,
            chat_title=user.chat_title or self.config.chat_title,
            owner_user_id=user.user_id,
        )

        try:
            existing_post = self.db.find_post_by_key(job.canonical_post_key)
            can_reuse_all = False
            if existing_post is not None:
                post_row, assets = existing_post
                # Strictly check file_id reuse ONLY within this user's own chat_id
                if assets and all(
                    self.db.find_reusable_file_id(target_chat_id, a.sha256, a.media_type) is not None
                    for a in assets
                ):
                    can_reuse_all = True
                    self.db.link_post_to_collection(col.id, post_row.id)

            if not can_reuse_all:
                self.db.update_bot_job(job.id, state="downloading", increment_attempt=True, clear_error=True)
                parsed = ParsedInstagramURL(
                    shortcode=job.canonical_post_key,
                    kind="reel" if "/reel/" in job.canonical_url else "p",
                    canonical_url=job.canonical_url,
                    raw_url=job.canonical_url,
                )
                downloaded_dir = self.downloader.download_post(parsed, col.slug)

                self.db.update_bot_job(job.id, state="processing")
                imported_col = scan_single_collection(
                    downloaded_dir,
                    collection_name=col.name,
                    probe_media=True,
                    max_photo_bytes=user_cfg.max_photo_bytes,
                    max_video_bytes=user_cfg.max_video_bytes,
                )
                if not imported_col.posts:
                    raise DownloadError("Downloaded folder contained no supported image or video files.")
                for p in imported_col.posts:
                    if not p.shortcode:
                        p.shortcode = job.canonical_post_key
                        p.canonical_post_key = job.canonical_post_key
                    if not p.source_url:
                        p.source_url = job.canonical_url
                self.db.ingest_scan(
                    ScanSummary(source_root=downloaded_dir, collections=[imported_col]),
                    owner_user_id=col.owner_user_id,
                )

            self.db.update_bot_job(job.id, state="uploading")
            plan = build_plan(
                db=self.db,
                config=user_cfg,
                collection_id=col.id,
                compress_oversized=self.compress_oversized,
            )
            plan.post_plans = [
                pp for pp in plan.post_plans if pp.post.canonical_post_key == job.canonical_post_key
            ]

            report = execute_migration(
                plan=plan,
                db=self.db,
                config=user_cfg,
                client=self.client,
                dry_run=False,
                as_document=self.as_document,
                compress_oversized=self.compress_oversized,
                derivatives_dir=self.derivatives_dir,
                upload_delay_seconds=0.0,
            )

            if report.aborted_reason:
                self.db.update_bot_job(job.id, state="failed", error_message=report.aborted_reason)
                self._notify_failure(reply_chat, reply_thread, job, report.aborted_reason)
                return None

            if report.assets_uncertain > 0:
                msg = "Upload timed out with uncertain outcome; verify in Telegram before retrying."
                self.db.update_bot_job(job.id, state="needs_manual_verification", error_message=msg)
                self._notify_failure(reply_chat, reply_thread, job, msg)
                return None

            if report.assets_failed > 0:
                err = next((r.error for r in report.results if r.error), "Upload failed.")
                self.db.update_bot_job(job.id, state="failed", error_message=err)
                self._notify_failure(reply_chat, reply_thread, job, err)
                return None

            if report.assets_uploaded == 0 and report.assets_reused == 0 and plan.oversized_count > 0:
                err = (
                    f"Video exceeds Telegram's {user_cfg.max_video_bytes / (1024 * 1024):.0f} MB limit "
                    "(skipped; original preserved locally)."
                )
                self.db.update_bot_job(job.id, state="failed", error_message=err)
                self._notify_failure(reply_chat, reply_thread, job, err)
                return None

            archived_rows = self.db.find_archived_collections_for_post(target_chat_id, job.canonical_post_key)
            col_entry = next((a for a in archived_rows if int(a["collection_id"]) == col.id), None)
            arch_thread = int(col_entry["message_thread_id"]) if col_entry else None
            arch_msg = int(col_entry["first_message_id"]) if col_entry else None
            msg_link = (
                build_telegram_message_link(target_chat_id, arch_thread, arch_msg)
                if arch_thread and arch_msg
                else None
            )

            self.db.update_bot_job(
                job.id,
                state="archived",
                archived_chat_id=target_chat_id,
                archived_thread_id=arch_thread,
                archived_message_id=arch_msg,
                clear_error=True,
            )

            reused_note = " (reused Telegram file_id)" if report.assets_reused and not report.assets_uploaded else ""
            confirm_text = f"Archived {job.canonical_post_key} into '{col.name}'{reused_note}."
            if msg_link:
                confirm_text += f"\n{msg_link}"

            reply_markup = None
            if col.name.lower() == INBOX_COLLECTION_NAME.lower():
                reply_markup = {
                    "inline_keyboard": [
                        [{"text": "📁 Organize into another collection", "callback_data": f"org:{job.id}"}]
                    ]
                }
            elif inbox_origin_job is not None and inbox_origin_job.archived_message_id:
                confirm_text += "\n\nCopy confirmed! Optionally remove the original Inbox message:"
                reply_markup = {
                    "inline_keyboard": [
                        [{"text": "🗑 Remove Inbox copy", "callback_data": f"delinbox:{inbox_origin_job.id}"}]
                    ]
                }

            self.client.send_bot_reply(
                chat_id=reply_chat,
                message_thread_id=reply_thread,
                reply_to_message_id=job.source_message_id,
                text=confirm_text,
                reply_markup=reply_markup,
            )
            return msg_link

        except (TelegramAuthError, TelegramDestinationError):
            raise
        except (DownloadError, TelegramAPIError, OSError) as exc:
            err_msg = redact_secret(str(exc))
            self.db.update_bot_job(job.id, state="failed", error_message=err_msg)
            self._notify_failure(reply_chat, reply_thread, job, err_msg)
            return None

    def _notify_failure(
        self,
        chat_id: int,
        thread_id: int | None,
        job: BotJobRow,
        error_text: str,
    ) -> None:
        try:
            self.client.send_bot_reply(
                chat_id=chat_id,
                message_thread_id=thread_id,
                reply_to_message_id=job.source_message_id,
                text=f"Job #{job.id} ({job.canonical_post_key}) did not complete: {error_text}",
            )
        except TelegramAPIError:
            pass
