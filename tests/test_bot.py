"""Comprehensive tests for live Instagram-to-Telegram saving bot (`python -m igarchive bot`)."""

from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path
from typing import Any

import httpx

from igarchive.bot import ArchiveBot
from igarchive.config import ArchiveConfig
from igarchive.db import ArchiveDB
from igarchive.downloader import DownloadError
from igarchive.telegram import TelegramClient
from igarchive.urls import ParsedInstagramURL, extract_instagram_urls, parse_instagram_url
from tests.helpers import make_image, make_video


class FakeDownloader:
    """Offline test downloader producing synthetic Reel, photo, mixed carousel, oversized, or failing results."""

    def __init__(self, root: Path, mode_by_shortcode: dict[str, str]) -> None:
        self.root = root
        self.mode_by_shortcode = mode_by_shortcode
        self.calls: list[tuple[str, str]] = []

    def download_post(self, parsed_url: ParsedInstagramURL, collection_slug: str) -> Path:
        self.calls.append((parsed_url.shortcode, collection_slug))
        mode = self.mode_by_shortcode.get(parsed_url.shortcode, "photo")
        if mode == "fail":
            raise DownloadError("Simulated Instagram download failure")

        out_dir = self.root / collection_slug / parsed_url.shortcode
        out_dir.mkdir(parents=True, exist_ok=True)

        if mode == "photo":
            img = make_image(out_dir / f"{parsed_url.shortcode}_01.jpg", color=(60, 120, 180))
            (out_dir / f"{img.name}.json").write_text(
                json.dumps(
                    {
                        "post_shortcode": parsed_url.shortcode,
                        "post_url": parsed_url.canonical_url,
                        "username": "photo_artist",
                        "description": "Sunlit architecture #minimal",
                        "num": 1,
                    }
                ),
                encoding="utf-8",
            )
        elif mode == "reel":
            vid = make_video(out_dir / f"{parsed_url.shortcode}_01.mp4", duration=2.0, width=480, height=854, with_audio=True)
            (out_dir / f"{vid.name}.json").write_text(
                json.dumps(
                    {
                        "post_shortcode": parsed_url.shortcode,
                        "post_url": parsed_url.canonical_url,
                        "username": "reel_creator",
                        "description": "Quick recipe reel 🍜",
                        "num": 1,
                    }
                ),
                encoding="utf-8",
            )
        elif mode == "carousel":
            p1 = make_image(out_dir / f"{parsed_url.shortcode}_01.jpg", color=(180, 40, 40))
            (out_dir / f"{p1.name}.json").write_text(
                json.dumps(
                    {
                        "sidecar_shortcode": parsed_url.shortcode,
                        "post_url": parsed_url.canonical_url,
                        "username": "car_creator",
                        "description": "Mixed carousel album",
                        "num": 1,
                    }
                ),
                encoding="utf-8",
            )
            v2 = make_video(out_dir / f"{parsed_url.shortcode}_02.mp4", duration=2.5, width=480, height=854, with_audio=True)
            (out_dir / f"{v2.name}.json").write_text(
                json.dumps(
                    {
                        "sidecar_shortcode": parsed_url.shortcode,
                        "post_url": parsed_url.canonical_url,
                        "username": "car_creator",
                        "description": "Mixed carousel album",
                        "num": 2,
                    }
                ),
                encoding="utf-8",
            )
        elif mode == "oversized":
            vid = out_dir / f"{parsed_url.shortcode}_01.mp4"
            vid.write_bytes(b"0" * 5000)
            (out_dir / f"{vid.name}.json").write_text(
                json.dumps({"post_shortcode": parsed_url.shortcode, "username": "big_vid", "description": "Huge video", "num": 1}),
                encoding="utf-8",
            )

        return out_dir


def _make_bot_telegram_client(
    *,
    archive_chat_id: int = -100555,
    owner_user_id: int = 777,
    rate_limit_once: bool = False,
) -> tuple[TelegramClient, dict[str, Any]]:
    state: dict[str, Any] = {
        "replies": [],
        "edits": [],
        "callbacks": [],
        "deletes": [],
        "topics": [],
        "uploads": [],
        "file_id_reuses": 0,
        "next_thread_id": 200,
        "next_msg_id": 1000,
        "rate_limited": False,
        "sleeps": [],
    }

    def handler(req: httpx.Request) -> httpx.Response:
        method = req.url.path.rsplit("/", 1)[-1]
        raw = req.content.decode("utf-8", errors="ignore")

        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 999, "username": "test_archive_bot"}})
        if method == "getChat":
            return httpx.Response(
                200,
                json={"ok": True, "result": {"id": archive_chat_id, "type": "supergroup", "title": "My IG", "is_forum": True}},
            )
        if method == "getChatMember":
            return httpx.Response(200, json={"ok": True, "result": {"status": "administrator", "can_manage_topics": True}})
        if method == "createForumTopic":
            state["next_thread_id"] += 1
            tid = state["next_thread_id"]
            state["topics"].append((tid, raw))
            return httpx.Response(200, json={"ok": True, "result": {"message_thread_id": tid, "name": "Topic"}})

        if rate_limit_once and not state["rate_limited"] and method in {"sendPhoto", "sendVideo", "sendMediaGroup"}:
            state["rate_limited"] = True
            return httpx.Response(
                429,
                json={"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 2}},
            )

        if method == "sendMessage":
            state["next_msg_id"] += 1
            qs = urllib.parse.parse_qs(raw)
            state["replies"].append((qs.get("text") or [raw])[0])
            return httpx.Response(200, json={"ok": True, "result": {"message_id": state["next_msg_id"]}})
        if method == "editMessageText":
            qs = urllib.parse.parse_qs(raw)
            state["edits"].append((qs.get("text") or [raw])[0])
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "answerCallbackQuery":
            state["callbacks"].append(raw)
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "deleteMessage":
            state["deletes"].append(raw)
            return httpx.Response(200, json={"ok": True, "result": True})

        if method == "sendPhoto":
            state["next_msg_id"] += 1
            mid = state["next_msg_id"]
            if "fid_" in raw:
                state["file_id_reuses"] += 1
            state["uploads"].append(("photo", mid))
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": mid, "photo": [{"file_id": f"fid_p_{mid}", "file_unique_id": f"up_{mid}"}]}},
            )
        if method == "sendVideo":
            state["next_msg_id"] += 1
            mid = state["next_msg_id"]
            if "fid_" in raw:
                state["file_id_reuses"] += 1
            state["uploads"].append(("video", mid))
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": mid, "video": {"file_id": f"fid_v_{mid}", "file_unique_id": f"uv_{mid}"}}},
            )
        if method == "sendMediaGroup":
            idx = raw.find('[{"type"')
            items = json.JSONDecoder().raw_decode(raw, idx)[0] if idx != -1 else [{}, {}]
            res = []
            for item in items:
                state["next_msg_id"] += 1
                mid = state["next_msg_id"]
                if str(item.get("media", "")).startswith("fid_"):
                    state["file_id_reuses"] += 1
                if item.get("type") == "video":
                    res.append({"message_id": mid, "media_group_id": "mg_bot", "video": {"file_id": f"fid_v_{mid}", "file_unique_id": f"uv_{mid}"}})
                else:
                    res.append({"message_id": mid, "media_group_id": "mg_bot", "photo": [{"file_id": f"fid_p_{mid}", "file_unique_id": f"up_{mid}"}]})
            state["uploads"].append(("media_group", len(res)))
            return httpx.Response(200, json={"ok": True, "result": res})

        return httpx.Response(404)

    client = TelegramClient(
        "12345678:AAFakeTokenValueForUnitTestsOnly",
        allowed_chat_id=archive_chat_id,
        allowed_reply_chat_ids={archive_chat_id, owner_user_id},
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=state["sleeps"].append,
    )
    return client, state


def test_url_detection_tracking_stripping_and_malicious_input_rejection() -> None:
    # Valid Instagram URLs with tracking parameters stripped
    u1 = parse_instagram_url("https://www.instagram.com/reel/DgW3wAATuCR/?igsh=MzRlODBiNWFlZA==&utm_source=ig_web_copy_link")
    assert u1 is not None
    assert u1.shortcode == "DgW3wAATuCR"
    assert u1.canonical_url == "https://www.instagram.com/reel/DgW3wAATuCR/"

    u2 = parse_instagram_url("https://m.instagram.com/some_creator/p/DftRhv3lOfA/?img_index=2")
    assert u2 is not None
    assert u2.shortcode == "DftRhv3lOfA"
    assert u2.canonical_url == "https://www.instagram.com/p/DftRhv3lOfA/"

    # Deduplicates same shortcode appearing twice with different tracking queries
    extracted = extract_instagram_urls(
        "Check this https://instagram.com/p/ABC12345/?utm_medium=share and https://www.instagram.com/p/ABC12345/?igsh=xyz"
    )
    assert len(extracted) == 1
    assert extracted[0].shortcode == "ABC12345"

    # Rejects SSRF, non-Instagram domains, file://, shell metacharacters, path traversal, and invalid paths
    malicious_urls = [
        "http://127.0.0.1/p/ABC12345/",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "https://evil-instagram.com/p/ABC12345/",
        "https://instagram.com.evil.org/reel/ABC12345/",
        "https://user:pass@www.instagram.com/p/ABC12345/",
        "https://www.instagram.com:8443/p/ABC12345/",
        "https://www.instagram.com/p/ABC12345/;rm%20-rf%20/",
        "https://www.instagram.com/p/ABC12345/`whoami`",
        "https://www.instagram.com/p/../../etc/passwd",
        "https://www.instagram.com/accounts/login/",
    ]
    for bad in malicious_urls:
        assert parse_instagram_url(bad) is None, f"Should have rejected: {bad}"


def test_bot_workflows_a_b_c_commands_duplicates_security_and_recovery(tmp_path: Path) -> None:
    cfg = ArchiveConfig(
        chat_id=-100555,
        chat_title="My IG",
        bot_id=999,
        bot_username="test_archive_bot",
        owner_user_id=777,
    )
    downloader = FakeDownloader(
        tmp_path / "live-dl",
        {
            "REEL001": "reel",
            "PHOTO01": "photo",
            "CAR0001": "carousel",
            "FAIL001": "fail",
            "INBOX01": "photo",
        },
    )
    client, state = _make_bot_telegram_client(rate_limit_once=True)

    with ArchiveDB(tmp_path / "bot.db") as db:
        bot = ArchiveBot(
            db=db,
            config=cfg,
            client=client,
            downloader=downloader,
            derivatives_dir=tmp_path / "deriv",
            sleep_fn=lambda _: None,
        )

        # 1. Security: Unauthorized user & unauthorized chat are strictly rejected
        assert bot.handle_update(
            {"message": {"message_id": 1, "from": {"id": 666}, "chat": {"id": 666}, "text": "https://instagram.com/p/PHOTO01/"}}
        ) is False
        assert bot.handle_update(
            {"message": {"message_id": 2, "from": {"id": 777}, "chat": {"id": -100999}, "text": "https://instagram.com/p/PHOTO01/"}}
        ) is False
        assert bot.handle_update(
            {"callback_query": {"id": "cb_bad", "from": {"id": 666}, "message": {"message_id": 1, "chat": {"id": 777}}, "data": "pick:1:1"}}
        ) is False
        assert len(state["replies"]) == 0
        assert len(db.list_bot_jobs()) == 0

        # 2. Invalid / malicious URL in DM receives clear rejection without downloading
        assert bot.handle_update(
            {"message": {"message_id": 3, "from": {"id": 777}, "chat": {"id": 777}, "text": "http://127.0.0.1/p/SECRET/"}}
        ) is True
        assert any("Unsupported or invalid URL" in r for r in state["replies"])
        assert len(downloader.calls) == 0

        # 3. /newcollection creates collection + Telegram topic
        bot.handle_update(
            {"message": {"message_id": 4, "from": {"id": 777}, "chat": {"id": 777}, "text": "/newcollection Recipes"}}
        )
        recipes = db.get_collection("Recipes")
        assert recipes is not None
        recipes_topic = db.get_topic(-100555, recipes.id)
        assert recipes_topic is not None

        # 4. Workflow A: Share Reel link directly into Recipes topic -> downloads & archives with 429 retry!
        bot.handle_update(
            {
                "message": {
                    "message_id": 5,
                    "from": {"id": 777},
                    "chat": {"id": -100555},
                    "message_thread_id": recipes_topic.message_thread_id,
                    "text": "https://www.instagram.com/reel/REEL001/?igsh=tracking123",
                }
            }
        )
        bot.process_pending_jobs()
        assert state["sleeps"] == [3.0]  # 429 retry_after=2 + 1s buffer
        assert any("Archived REEL001 into 'Recipes'" in r for r in state["replies"])
        assert db.find_archived_collections_for_post(-100555, "REEL001")[0]["collection_name"] == "Recipes"

        # 5. Workflow B: Share mixed carousel in DM -> click "New collection" -> reply with name -> archives!
        bot.handle_update(
            {"message": {"message_id": 6, "from": {"id": 777}, "chat": {"id": 777}, "text": "https://www.instagram.com/p/CAR0001/"}}
        )
        car_job = db.list_bot_jobs(state="awaiting_collection")[0]
        bot.handle_update(
            {
                "callback_query": {
                    "id": "cb_newcol",
                    "from": {"id": 777},
                    "message": {"message_id": 1005, "chat": {"id": 777}},
                    "data": f"newcol:{car_job.id}",
                }
            }
        )
        bot.handle_update(
            {"message": {"message_id": 7, "from": {"id": 777}, "chat": {"id": 777}, "text": "Design Inspo"}}
        )
        bot.process_pending_jobs()
        assert any(u == ("media_group", 2) for u in state["uploads"])
        assert db.find_archived_collections_for_post(-100555, "CAR0001")[0]["collection_name"] == "Design Inspo"

        # 6. Duplicate post shared in DM -> pick second collection -> REUSES file_id without re-downloading!
        dl_calls_before = len(downloader.calls)
        bot.handle_update(
            {"message": {"message_id": 8, "from": {"id": 777}, "chat": {"id": 777}, "text": "https://instagram.com/reel/REEL001/"}}
        )
        assert any("Already archived in: Recipes" in r for r in state["replies"])
        dup_job = db.list_bot_jobs(state="awaiting_collection")[0]
        design_col = db.get_collection("Design Inspo")
        assert design_col is not None
        bot.handle_update(
            {
                "callback_query": {
                    "id": "cb_pick_dup",
                    "from": {"id": 777},
                    "message": {"message_id": 1010, "chat": {"id": 777}},
                    "data": f"pick:{dup_job.id}:{design_col.id}",
                }
            }
        )
        bot.process_pending_jobs()
        assert len(downloader.calls) == dl_calls_before  # Did NOT re-download!
        assert state["file_id_reuses"] >= 1
        assert len(db.find_archived_collections_for_post(-100555, "REEL001")) == 2

        # 7. Workflow C: Quick save to Inbox -> organize copy to Recipes -> confirm Inbox removal
        bot.handle_update(
            {"message": {"message_id": 9, "from": {"id": 777}, "chat": {"id": 777}, "text": "https://instagram.com/p/INBOX01/"}}
        )
        inbox_job = db.list_bot_jobs(state="awaiting_collection")[0]
        bot.handle_update(
            {
                "callback_query": {
                    "id": "cb_inbox",
                    "from": {"id": 777},
                    "message": {"message_id": 1020, "chat": {"id": 777}},
                    "data": f"inbox:{inbox_job.id}",
                }
            }
        )
        bot.process_pending_jobs()
        # Should NOT delete automatically
        assert len(state["deletes"]) == 0
        # Attempting delete BEFORE copying to another collection must be refused!
        bot.handle_update(
            {
                "callback_query": {
                    "id": "cb_del_too_early",
                    "from": {"id": 777},
                    "message": {"message_id": 1021, "chat": {"id": 777}},
                    "data": f"delinbox:{inbox_job.id}",
                }
            }
        )
        assert len(state["deletes"]) == 0

        # Now copy from Inbox -> Recipes via orgpick, THEN confirm delinbox
        bot.handle_update(
            {
                "callback_query": {
                    "id": "cb_orgpick",
                    "from": {"id": 777},
                    "message": {"message_id": 1022, "chat": {"id": 777}},
                    "data": f"orgpick:{inbox_job.id}:{recipes.id}",
                }
            }
        )
        bot.handle_update(
            {
                "callback_query": {
                    "id": "cb_del_ok",
                    "from": {"id": 777},
                    "message": {"message_id": 1023, "chat": {"id": 777}},
                    "data": f"delinbox:{inbox_job.id}",
                }
            }
        )
        assert len(state["deletes"]) == 1

        # 8. Failed download + /retry + /cancel + /search + /recent + /status + /collections
        bot.handle_update(
            {
                "message": {
                    "message_id": 10,
                    "from": {"id": 777},
                    "chat": {"id": -100555},
                    "message_thread_id": recipes_topic.message_thread_id,
                    "text": "https://instagram.com/p/FAIL001/",
                }
            }
        )
        bot.process_pending_jobs()
        failed_jobs = db.list_bot_jobs(state="failed")
        assert len(failed_jobs) == 1

        bot.handle_update({"message": {"message_id": 11, "from": {"id": 777}, "chat": {"id": 777}, "text": "/retry"}})
        assert len(db.list_bot_jobs(state="pending")) == 1
        bot.handle_update({"message": {"message_id": 12, "from": {"id": 777}, "chat": {"id": 777}, "text": "/cancel"}})
        assert len(db.list_bot_jobs(state="pending")) == 0

        for cmd in ("/collections", "/recent", "/search recipe", "/status", "/help"):
            bot.handle_update({"message": {"message_id": 20, "from": {"id": 777}, "chat": {"id": 777}, "text": cmd}})
        assert any("Search results for 'recipe'" in r for r in state["replies"])

        # 9. Restart recovery: downloading/processing -> pending; uploading -> needs_manual_verification
        j_dl = db.enqueue_bot_job(
            canonical_post_key="REC1",
            canonical_url="https://www.instagram.com/p/REC1/",
            source_chat_id=777,
            target_collection_id=recipes.id,
            state="downloading",
        )
        j_up = db.enqueue_bot_job(
            canonical_post_key="REC2",
            canonical_url="https://www.instagram.com/p/REC2/",
            source_chat_id=777,
            target_collection_id=recipes.id,
            state="uploading",
        )
        rec = bot.startup_recover()
        assert rec == {"reset_to_pending": 1, "marked_manual_verification": 1}
        assert db.get_bot_job(j_dl.id).state == "pending"  # type: ignore[union-attr]
        assert db.get_bot_job(j_up.id).state == "needs_manual_verification"  # type: ignore[union-attr]


def test_bot_oversized_video_skipped_cleanly(tmp_path: Path) -> None:
    cfg = ArchiveConfig(
        chat_id=-100555,
        chat_title="My IG",
        bot_id=999,
        bot_username="test_archive_bot",
        owner_user_id=777,
        max_video_bytes=1024,  # 1 KB limit so 5 KB dummy video triggers oversized skip
    )
    downloader = FakeDownloader(tmp_path / "dl", {"HUGEVID": "oversized"})
    client, state = _make_bot_telegram_client()

    with ArchiveDB(tmp_path / "oversized.db") as db:
        col = db.create_or_get_collection("Videos")
        db.save_topic(chat_id=-100555, collection_id=col.id, topic_name="Videos", message_thread_id=205)
        bot = ArchiveBot(db=db, config=cfg, client=client, downloader=downloader, sleep_fn=lambda _: None)

        bot.handle_update(
            {
                "message": {
                    "message_id": 1,
                    "from": {"id": 777},
                    "chat": {"id": -100555},
                    "message_thread_id": 205,
                    "text": "https://www.instagram.com/reel/HUGEVID/",
                }
            }
        )
        bot.process_pending_jobs()
        assert any("exceeds Telegram's" in r for r in state["replies"])
        assert len(state["uploads"]) == 0
