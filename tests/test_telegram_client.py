"""Tests for TelegramClient safety guards, 429 retry_after, auth errors, webhook conflicts, and ambiguous timeouts."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from igarchive.setup_wizard import find_setup_message_in_updates
from igarchive.telegram import (
    MediaGroupUploadItem,
    TelegramAmbiguousUploadError,
    TelegramAuthError,
    TelegramClient,
    TelegramDestinationError,
    TelegramWebhookConflictError,
)
from tests.helpers import make_image


def test_verify_private_forum_rejects_public_and_non_forum_and_non_admin() -> None:
    def make_client(chat_obj: dict, member_obj: dict) -> TelegramClient:
        def handler(req: httpx.Request) -> httpx.Response:
            method = req.url.path.rsplit("/", 1)[-1]
            if method == "getMe":
                return httpx.Response(200, json={"ok": True, "result": {"id": 999, "username": "testbot"}})
            if method == "getChat":
                return httpx.Response(200, json={"ok": True, "result": chat_obj})
            if method == "getChatMember":
                return httpx.Response(200, json={"ok": True, "result": member_obj})
            return httpx.Response(404)

        return TelegramClient(
            "12345678:AAFakeTokenValueForUnitTestsOnly",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )

    # Rejects publicly discoverable group (has username)
    c_public = make_client(
        {"id": -1001, "type": "supergroup", "title": "Public", "username": "public_grp", "is_forum": True},
        {"status": "administrator", "can_manage_topics": True},
    )
    with pytest.raises(TelegramDestinationError, match="publicly discoverable"):
        c_public.verify_private_forum_destination(-1001, bot_id=999)

    # Rejects group without forum topics enabled
    c_noforum = make_client(
        {"id": -1001, "type": "supergroup", "title": "NoForum", "is_forum": False},
        {"status": "administrator", "can_manage_topics": True},
    )
    with pytest.raises(TelegramDestinationError, match="Forum Topics"):
        c_noforum.verify_private_forum_destination(-1001, bot_id=999)

    # Rejects admin without can_manage_topics
    c_notopics = make_client(
        {"id": -1001, "type": "supergroup", "title": "PrivateForum", "is_forum": True},
        {"status": "administrator", "can_manage_topics": False},
    )
    with pytest.raises(TelegramAuthError, match="can_manage_topics"):
        c_notopics.verify_private_forum_destination(-1001, bot_id=999)

    # Succeeds for valid private forum supergroup with admin topic rights
    c_ok = make_client(
        {"id": -1001, "type": "supergroup", "title": "My Private Archive", "is_forum": True},
        {"status": "administrator", "can_manage_topics": True},
    )
    verified = c_ok.verify_private_forum_destination(-1001, bot_id=999)
    assert verified["chat"]["title"] == "My Private Archive"


def test_prevents_accidental_upload_to_other_group_or_general_topic(tmp_path: Path) -> None:
    photo = make_image(tmp_path / "p.jpg")
    client = TelegramClient(
        "12345678:AAFakeTokenValueForUnitTestsOnly",
        allowed_chat_id=-100999,
        http_client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True, "result": {}}))),
    )

    with pytest.raises(TelegramDestinationError, match="configured private archive chat_id"):
        client.send_photo(chat_id=-100777, message_thread_id=42, photo_path=photo)

    with pytest.raises(TelegramDestinationError, match="General"):
        client.send_photo(chat_id=-100999, message_thread_id=1, photo_path=photo)


def test_429_retry_after_and_409_webhook_conflict_and_ambiguous_timeout(tmp_path: Path) -> None:
    photo = make_image(tmp_path / "p.jpg")
    sleeps: list[float] = []
    calls = {"count": 0}

    def retry_handler(req: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(
                429,
                json={"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 3}},
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "message_id": 10,
                    "photo": [{"file_id": "fid_1", "file_unique_id": "funiq_1"}],
                },
            },
        )

    client = TelegramClient(
        "12345678:AAFakeTokenValueForUnitTestsOnly",
        allowed_chat_id=-1001,
        http_client=httpx.Client(transport=httpx.MockTransport(retry_handler)),
        sleep_fn=sleeps.append,
    )
    res = client.send_photo(chat_id=-1001, message_thread_id=55, photo_path=photo, caption="Hi")
    assert res.file_id == "fid_1"
    assert sleeps == [4.0]  # retry_after (3) + 1s buffer

    # Webhook 409 conflict must NOT be auto-deleted
    c_webhook = TelegramClient(
        "12345678:AAFakeTokenValueForUnitTestsOnly",
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    409,
                    json={"ok": False, "error_code": 409, "description": "Conflict: can't use getUpdates method while webhook is active"},
                )
            )
        ),
    )
    with pytest.raises(TelegramWebhookConflictError):
        c_webhook.get_updates()

    # ReadTimeout during mutating upload raises TelegramAmbiguousUploadError WITHOUT retrying!
    timeout_attempts = {"count": 0}

    def timeout_handler(req: httpx.Request) -> httpx.Response:
        timeout_attempts["count"] += 1
        raise httpx.ReadTimeout("Timed out waiting for Telegram response")

    c_timeout = TelegramClient(
        "12345678:AAFakeTokenValueForUnitTestsOnly",
        allowed_chat_id=-1001,
        http_client=httpx.Client(transport=httpx.MockTransport(timeout_handler)),
        max_retries=3,
    )
    with pytest.raises(TelegramAmbiguousUploadError):
        c_timeout.send_photo(chat_id=-1001, message_thread_id=55, photo_path=photo)
    assert timeout_attempts["count"] == 1  # Never blindly retried!


def test_send_media_group_mixed_photo_and_video_and_setup_discovery(tmp_path: Path) -> None:
    p1 = make_image(tmp_path / "1.jpg")
    v2 = tmp_path / "2.mp4"
    v2.write_bytes(b"fake-video-bytes")

    captured: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = req.content
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": [
                    {"message_id": 101, "media_group_id": "mg_1", "photo": [{"file_id": "fp1", "file_unique_id": "up1"}]},
                    {"message_id": 102, "media_group_id": "mg_1", "video": {"file_id": "fv2", "file_unique_id": "uv2"}},
                ],
            },
        )

    client = TelegramClient(
        "12345678:AAFakeTokenValueForUnitTestsOnly",
        allowed_chat_id=-1001,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    sent = client.send_media_group(
        chat_id=-1001,
        message_thread_id=88,
        items=[
            MediaGroupUploadItem(media_type="photo", file_path=p1, caption="Mixed album"),
            MediaGroupUploadItem(media_type="video", file_path=v2, width=720, height=1280, duration=12),
        ],
    )
    assert len(sent) == 2
    assert sent[0].file_id == "fp1"
    assert sent[1].file_id == "fv2"
    assert b"attach://file_0" in captured["body"]
    assert b"attach://file_1" in captured["body"]

    # Setup command discovery in getUpdates
    updates = [
        {"update_id": 1, "message": {"text": "hello", "chat": {"id": 123}}},
        {
            "update_id": 2,
            "message": {
                "text": "/igarchive_setup_abcd@test_archive_bot",
                "chat": {"id": -100555, "title": "My Private IG Archive"},
                "from": {"id": 777},
            },
        },
    ]
    found = find_setup_message_in_updates(updates, "/igarchive_setup_abcd")
    assert found is not None
    assert found.chat_id == -100555
    assert found.sender_user_id == 777
