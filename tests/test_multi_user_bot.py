"""Tests for multi-friend allowlist, self-service /bind, strict isolation, DB migration, and friends CLI."""

from __future__ import annotations

import json
import sqlite3
import urllib.parse
from pathlib import Path
from typing import Any

import httpx
from click.testing import CliRunner

from igarchive.bot import ArchiveBot
from igarchive.cli import main
from igarchive.config import ArchiveConfig
from igarchive.db import ArchiveDB
from igarchive.telegram import TelegramClient
from tests.test_bot import FakeDownloader


def _make_multi_user_mock_client(
    *,
    owner_chat_id: int = -100100,
    owner_user_id: int = 1001,
    chats_meta: dict[int, dict[str, Any]] | None = None,
) -> tuple[TelegramClient, dict[str, Any]]:
    meta = chats_meta or {
        owner_chat_id: {"id": owner_chat_id, "type": "supergroup", "title": "Owner Archive", "is_forum": True},
        -100200: {"id": -100200, "type": "supergroup", "title": "Friend Archive", "is_forum": True},
        -100300: {"id": -100300, "type": "supergroup", "title": "Public Bad Group", "username": "public_grp", "is_forum": True},
    }
    state: dict[str, Any] = {
        "replies": [],  # (chat_id, text)
        "uploads": [],  # (chat_id, method, msg_id)
        "next_thread_id": 300,
        "next_msg_id": 2000,
    }

    def handler(req: httpx.Request) -> httpx.Response:
        method = req.url.path.rsplit("/", 1)[-1]
        raw = req.content.decode("utf-8", errors="ignore")
        qs = urllib.parse.parse_qs(raw)

        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 999, "username": "test_archive_bot"}})
        if method == "getChat":
            cid = int(qs["chat_id"][0])
            return httpx.Response(200, json={"ok": True, "result": meta[cid]})
        if method == "getChatMember":
            return httpx.Response(200, json={"ok": True, "result": {"status": "administrator", "can_manage_topics": True}})
        if method == "createForumTopic":
            state["next_thread_id"] += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_thread_id": state["next_thread_id"], "name": "Topic"}})
        if method == "sendMessage":
            state["next_msg_id"] += 1
            cid = int(qs["chat_id"][0])
            txt = (qs.get("text") or [""])[0]
            state["replies"].append((cid, txt))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": state["next_msg_id"]}})
        if method == "editMessageText":
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "answerCallbackQuery":
            return httpx.Response(200, json={"ok": True, "result": True})
        if method in {"sendPhoto", "sendVideo"}:
            state["next_msg_id"] += 1
            mid = state["next_msg_id"]
            # Extract chat_id from multipart or form
            import re

            m = re.search(r'name="chat_id"\r\n\r\n(-?\d+)', raw)
            cid = int(m.group(1)) if m else int(qs["chat_id"][0])
            state["uploads"].append((cid, method, mid))
            if method == "sendPhoto":
                return httpx.Response(
                    200,
                    json={"ok": True, "result": {"message_id": mid, "photo": [{"file_id": f"fid_{mid}", "file_unique_id": f"u_{mid}"}]}},
                )
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": mid, "video": {"file_id": f"fid_{mid}", "file_unique_id": f"u_{mid}"}}},
            )

        return httpx.Response(404)

    client = TelegramClient(
        "12345678:AAFakeTokenValueForUnitTestsOnly",
        allowed_chat_ids={owner_chat_id},
        allowed_reply_chat_ids={owner_chat_id, owner_user_id},
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )
    return client, state


def test_multi_friend_allowlist_self_bind_strict_isolation_and_revocation(tmp_path: Path) -> None:
    owner_id = 1001
    friend_id = 2002
    stranger_id = 3003
    owner_chat = -100100
    friend_chat = -100200
    public_chat = -100300

    cfg = ArchiveConfig(
        chat_id=owner_chat,
        chat_title="Owner Archive",
        bot_id=999,
        bot_username="test_archive_bot",
        owner_user_id=owner_id,
    )
    downloader = FakeDownloader(tmp_path / "dl", {"OWN0001": "photo", "FRD0001": "photo"})
    client, state = _make_multi_user_mock_client(owner_chat_id=owner_chat, owner_user_id=owner_id)

    with ArchiveDB(tmp_path / "multi.db") as db:
        bot = ArchiveBot(db=db, config=cfg, client=client, downloader=downloader, sleep_fn=lambda _: None)

        # 1. Friend is NOT allowlisted yet -> rejected silently
        assert bot.handle_update(
            {"message": {"message_id": 1, "from": {"id": friend_id}, "chat": {"id": friend_id}, "text": "/start"}}
        ) is False
        assert len(state["replies"]) == 0

        # 2. Owner allowlists friend via /addfriend
        assert bot.handle_update(
            {"message": {"message_id": 2, "from": {"id": owner_id}, "chat": {"id": owner_id}, "text": f"/addfriend {friend_id}"}}
        ) is True
        assert any(cid == owner_id and "Allowlisted friend" in txt for cid, txt in state["replies"])

        # 3. Friend CANNOT run owner-only /addfriend
        assert bot.handle_update(
            {"message": {"message_id": 3, "from": {"id": friend_id}, "chat": {"id": friend_id}, "text": f"/addfriend {stranger_id}"}}
        ) is True
        assert any(cid == friend_id and "Only the bot owner" in txt for cid, txt in state["replies"])
        assert db.get_bot_user(stranger_id) is None

        # 4. Friend runs /bind -> gets one-time bind code
        bot.handle_update(
            {"message": {"message_id": 4, "from": {"id": friend_id}, "chat": {"id": friend_id}, "text": "/bind"}}
        )
        friend_row = db.get_bot_user(friend_id)
        assert friend_row is not None and friend_row.pending_bind_code is not None
        bind_code = friend_row.pending_bind_code

        # 5. Binding a PUBLIC group is rejected
        bot.handle_update(
            {"message": {"message_id": 5, "from": {"id": friend_id}, "chat": {"id": public_chat}, "text": bind_code}}
        )
        assert db.get_bot_user(friend_id).chat_id is None  # type: ignore[union-attr]
        assert any(cid == friend_id and "publicly discoverable" in txt for cid, txt in state["replies"])

        # 6. Binding the OWNER's already-bound group is rejected
        bot.handle_update(
            {"message": {"message_id": 6, "from": {"id": friend_id}, "chat": {"id": owner_chat}, "text": bind_code}}
        )
        assert db.get_bot_user(friend_id).chat_id is None  # type: ignore[union-attr]
        assert any(cid == friend_id and "already bound" in txt for cid, txt in state["replies"])

        # 7. Binding friend's own private forum supergroup succeeds!
        bot.handle_update(
            {"message": {"message_id": 7, "from": {"id": friend_id}, "chat": {"id": friend_chat}, "text": bind_code}}
        )
        bound_friend = db.get_bot_user(friend_id)
        assert bound_friend is not None and bound_friend.chat_id == friend_chat

        # 8. Isolation: Owner creates "Recipes" & archives OWN0001; Friend creates "Recipes" & archives FRD0001
        bot.handle_update(
            {"message": {"message_id": 8, "from": {"id": owner_id}, "chat": {"id": owner_id}, "text": "/newcollection Recipes"}}
        )
        bot.handle_update(
            {"message": {"message_id": 9, "from": {"id": friend_id}, "chat": {"id": friend_id}, "text": "/newcollection Recipes"}}
        )
        owner_col = db.get_collection("Recipes", owner_user_id=owner_id, include_legacy_null=True)
        friend_col = db.get_collection("Recipes", owner_user_id=friend_id, include_legacy_null=False)
        assert owner_col is not None and friend_col is not None
        assert owner_col.id != friend_col.id

        owner_topic = db.get_topic(owner_chat, owner_col.id)
        friend_topic = db.get_topic(friend_chat, friend_col.id)
        assert owner_topic is not None and friend_topic is not None

        # Share posts directly into each user's respective group topic
        bot.handle_update(
            {
                "message": {
                    "message_id": 10,
                    "from": {"id": owner_id},
                    "chat": {"id": owner_chat},
                    "message_thread_id": owner_topic.message_thread_id,
                    "text": "https://www.instagram.com/p/OWN0001/",
                }
            }
        )
        bot.handle_update(
            {
                "message": {
                    "message_id": 11,
                    "from": {"id": friend_id},
                    "chat": {"id": friend_chat},
                    "message_thread_id": friend_topic.message_thread_id,
                    "text": "https://www.instagram.com/p/FRD0001/",
                }
            }
        )
        bot.process_pending_jobs()

        # Verify uploads landed strictly in each user's OWN private chat_id!
        upload_chats = [cid for cid, _, _ in state["uploads"]]
        assert owner_chat in upload_chats
        assert friend_chat in upload_chats

        # Friend's /search cannot see Owner's post!
        state["replies"].clear()
        bot.handle_update(
            {"message": {"message_id": 12, "from": {"id": friend_id}, "chat": {"id": friend_id}, "text": "/search OWN0001"}}
        )
        assert any(cid == friend_id and "No archived posts matching" in txt for cid, txt in state["replies"])

        # Friend cannot craft a callback_query targeting Owner's collection
        bot.handle_update(
            {"message": {"message_id": 13, "from": {"id": friend_id}, "chat": {"id": friend_id}, "text": "https://www.instagram.com/p/FRD0002/"}}
        )
        f_job = db.list_bot_jobs(state="awaiting_collection", owner_user_id=friend_id)[0]
        bot.handle_update(
            {
                "callback_query": {
                    "id": "cb_cross_tenant",
                    "from": {"id": friend_id},
                    "message": {"message_id": 2020, "chat": {"id": friend_id}},
                    "data": f"pick:{f_job.id}:{owner_col.id}",
                }
            }
        )
        # Job must STILL be awaiting_collection (cross-user collection rejected!)
        assert db.get_bot_job(f_job.id).state == "awaiting_collection"  # type: ignore[union-attr]

        # 9. Owner revokes friend -> friend immediately blocked
        bot.handle_update(
            {"message": {"message_id": 14, "from": {"id": owner_id}, "chat": {"id": owner_id}, "text": f"/removefriend {friend_id}"}}
        )
        assert bot.handle_update(
            {"message": {"message_id": 15, "from": {"id": friend_id}, "chat": {"id": friend_id}, "text": "/collections"}}
        ) is False


def test_legacy_sqlite_migration_and_friends_cli(tmp_path: Path) -> None:
    # Simulate an older v0.1.0 DB created BEFORE `owner_user_id` columns existed
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE collections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            source_dir TEXT,
            previous_names_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE bot_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            canonical_post_key TEXT NOT NULL,
            canonical_url TEXT NOT NULL,
            source_chat_id INTEGER NOT NULL,
            source_message_id INTEGER,
            source_thread_id INTEGER,
            target_collection_id INTEGER,
            state TEXT NOT NULL,
            error_message TEXT,
            archived_chat_id INTEGER,
            archived_thread_id INTEGER,
            archived_message_id INTEGER,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO collections (slug, name, created_at, updated_at)
        VALUES ('legacy-col', 'Legacy Col', '2026-01-01', '2026-01-01');
        """
    )
    conn.commit()
    conn.close()

    # Opening ArchiveDB must seamlessly add the new columns & preserve legacy rows
    with ArchiveDB(db_path) as db:
        cols = db.list_collections(owner_user_id=1001, include_legacy_null=True)
        assert len(cols) == 1 and cols[0].name == "Legacy Col"
        assert db.list_collections(owner_user_id=2002, include_legacy_null=False) == []

    # Test `igarchive friends add / list / remove` CLI
    runner = CliRunner()
    cfg_path = tmp_path / "cfg.json"
    base = ["--db", str(db_path), "--config", str(cfg_path)]

    r_add = runner.invoke(main, [*base, "friends", "add", "555001", "--username", "alex"])
    assert r_add.exit_code == 0, r_add.output
    assert "555001" in r_add.output

    r_list = runner.invoke(main, [*base, "friends", "list"])
    assert r_list.exit_code == 0, r_list.output
    assert "555001" in r_list.output

    r_rem = runner.invoke(main, [*base, "friends", "remove", "555001"])
    assert r_rem.exit_code == 0, r_rem.output
    assert "Revoked" in r_rem.output
