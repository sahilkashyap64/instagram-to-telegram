"""End-to-end tests: topics, multi-collection file_id reuse, >10 carousel batching, oversized/missing, resume, dry-run, CLI."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
from click.testing import CliRunner

from igarchive.cli import main
from igarchive.config import ArchiveConfig, save_config
from igarchive.db import ArchiveDB
from igarchive.importer import scan_archive
from igarchive.migrator import build_plan, execute_migration
from igarchive.telegram import TelegramClient
from tests.helpers import make_image


def _make_mock_telegram(
    *,
    fail_on_call: int | None = None,
    timeout_on_call: int | None = None,
    auth_fail_on_call: int | None = None,
) -> tuple[TelegramClient, dict]:
    state = {
        "topics_created": [],
        "photos_uploaded": 0,
        "videos_uploaded": 0,
        "media_groups": 0,
        "messages_sent": 0,
        "file_id_reuses": 0,
        "next_thread_id": 100,
        "next_msg_id": 500,
        "upload_calls": 0,
    }

    def handler(req: httpx.Request) -> httpx.Response:
        method = req.url.path.rsplit("/", 1)[-1]
        raw_body = req.content.decode("utf-8", errors="ignore")

        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 999, "username": "test_archive_bot"}})
        if method == "getChat":
            return httpx.Response(
                200,
                json={"ok": True, "result": {"id": -100123456, "type": "supergroup", "title": "Private Archive", "is_forum": True}},
            )
        if method == "getChatMember":
            return httpx.Response(
                200,
                json={"ok": True, "result": {"status": "administrator", "can_manage_topics": True}},
            )
        if method == "createForumTopic":
            state["next_thread_id"] += 1
            tid = state["next_thread_id"]
            state["topics_created"].append((tid, raw_body))
            return httpx.Response(200, json={"ok": True, "result": {"message_thread_id": tid, "name": "Topic"}})

        if method in {"sendPhoto", "sendVideo", "sendMediaGroup", "sendDocument"}:
            state["upload_calls"] += 1
            if auth_fail_on_call and state["upload_calls"] == auth_fail_on_call:
                return httpx.Response(403, json={"ok": False, "error_code": 403, "description": "Forbidden: bot was kicked"})
            if timeout_on_call and state["upload_calls"] == timeout_on_call:
                raise httpx.ReadTimeout("Simulated ambiguous upload timeout")
            if fail_on_call and state["upload_calls"] == fail_on_call:
                return httpx.Response(400, json={"ok": False, "error_code": 400, "description": "Bad Request: simulated error"})

        if method == "sendPhoto":
            state["next_msg_id"] += 1
            if "fid_" in raw_body:
                state["file_id_reuses"] += 1
            else:
                state["photos_uploaded"] += 1
            mid = state["next_msg_id"]
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": mid, "photo": [{"file_id": f"fid_p_{mid}", "file_unique_id": f"up_{mid}"}]}},
            )
        if method == "sendDocument":
            state["next_msg_id"] += 1
            state["photos_uploaded"] += 1
            mid = state["next_msg_id"]
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": mid, "document": {"file_id": f"fid_d_{mid}", "file_unique_id": f"ud_{mid}"}}},
            )
        if method == "sendVideo":
            state["next_msg_id"] += 1
            if "fid_" in raw_body:
                state["file_id_reuses"] += 1
            else:
                state["videos_uploaded"] += 1
            mid = state["next_msg_id"]
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": mid, "video": {"file_id": f"fid_v_{mid}", "file_unique_id": f"uv_{mid}"}}},
            )
        if method == "sendMediaGroup":
            state["media_groups"] += 1
            # Parse media count from multipart or form data
            import re

            m = re.search(r"\[.*\]", raw_body, re.DOTALL)
            items = json.loads(m.group(0)) if m else [{}, {}]
            results = []
            for item in items:
                state["next_msg_id"] += 1
                mid = state["next_msg_id"]
                if str(item.get("media", "")).startswith("fid_"):
                    state["file_id_reuses"] += 1
                if item.get("type") == "video":
                    results.append({"message_id": mid, "media_group_id": f"mg_{state['media_groups']}", "video": {"file_id": f"fid_v_{mid}", "file_unique_id": f"uv_{mid}"}})
                else:
                    results.append({"message_id": mid, "media_group_id": f"mg_{state['media_groups']}", "photo": [{"file_id": f"fid_p_{mid}", "file_unique_id": f"up_{mid}"}]})
            return httpx.Response(200, json={"ok": True, "result": results})
        if method == "sendMessage":
            state["messages_sent"] += 1
            state["next_msg_id"] += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": state["next_msg_id"]}})

        return httpx.Response(404)

    client = TelegramClient(
        "12345678:AAFakeTokenValueForUnitTestsOnly",
        allowed_chat_id=-100123456,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )
    return client, state


def test_full_migration_multi_collection_file_id_reuse_large_carousel_oversized_and_dedup(tmp_path: Path) -> None:
    archive_root = tmp_path / "instagram-archive"

    # Collection 1: photo + 12-item carousel (tests 10 + 2 splitting!) + oversized video + long caption
    c1 = archive_root / "Collection One"
    p_shared = c1 / "post_shared"
    shared_img = make_image(p_shared / "shared.jpg", color=(55, 66, 77))
    (p_shared / "metadata.json").write_text(
        json.dumps({"shortcode": "SHARED1", "username": "alice", "caption": "Shared post " + ("x" * 1200)}),
        encoding="utf-8",
    )

    p_big_car = c1 / "post_big_carousel"
    for i in range(1, 13):
        make_image(p_big_car / f"{i:02d}.jpg", color=(i * 15, 40, 80))
    (p_big_car / "metadata.json").write_text(
        json.dumps({"shortcode": "BIGCAR12", "username": "bob", "caption": "12-slide carousel"}),
        encoding="utf-8",
    )

    p_oversized = c1 / "post_oversized"
    p_oversized.mkdir(parents=True)
    (p_oversized / "huge.mp4").write_bytes(b"0" * 5000)  # We'll set config.max_video_bytes = 1024 to test oversized!
    (p_oversized / "metadata.json").write_text(json.dumps({"shortcode": "HUGE1"}), encoding="utf-8")

    # Collection 2: contains the EXACT same post (`SHARED1`) -> must reuse Telegram file_id!
    c2 = archive_root / "Collection Two 🚀"
    p_shared_2 = c2 / "post_shared"
    p_shared_2.mkdir(parents=True)
    (p_shared_2 / "shared.jpg").write_bytes(shared_img.read_bytes())
    (p_shared_2 / "metadata.json").write_text(
        json.dumps({"shortcode": "SHARED1", "username": "alice", "caption": "Shared post"}),
        encoding="utf-8",
    )

    cfg = ArchiveConfig(
        chat_id=-100123456,
        chat_title="Private Archive",
        bot_id=999,
        bot_username="test_archive_bot",
        max_video_bytes=1024,  # 1 KB limit so huge.mp4 triggers oversized skip
    )
    db_path = tmp_path / "archive.db"
    summary = scan_archive(archive_root, probe_media=False)

    with ArchiveDB(db_path) as db:
        db.ingest_scan(summary)

        # 1. Dry-run produces ZERO Telegram mutations
        plan_dry = build_plan(db=db, config=cfg)
        assert plan_dry.oversized_count == 1
        assert plan_dry.total_carousels == 1
        rep_dry = execute_migration(plan=plan_dry, db=db, config=cfg, client=None, dry_run=True)
        assert rep_dry.dry_run is True
        assert rep_dry.assets_uploaded == 0

        # 2. Live execution on Collection One first
        client, state = _make_mock_telegram()
        plan_c1 = build_plan(db=db, config=cfg, collection_name="Collection One")
        rep_c1 = execute_migration(
            plan=plan_c1,
            db=db,
            config=cfg,
            client=client,
            dry_run=False,
            derivatives_dir=tmp_path / "deriv",
            upload_delay_seconds=0.0,
        )
        assert rep_c1.assets_uploaded == 13  # 1 shared photo + 12 carousel items
        assert rep_c1.assets_skipped == 1  # 1 oversized video skipped
        assert state["media_groups"] == 2  # 12-item carousel split into batch of 10 + batch of 2!
        assert state["messages_sent"] >= 1  # Overflow caption > 1024 sent as follow-up message!
        assert len(state["topics_created"]) == 1

        # 3. Live execution on Collection Two -> reuses file_id for SHARED1 without re-uploading binary!
        plan_c2 = build_plan(db=db, config=cfg, collection_name="Collection Two 🚀")
        assert plan_c2.reusable_count == 1
        rep_c2 = execute_migration(
            plan=plan_c2,
            db=db,
            config=cfg,
            client=client,
            dry_run=False,
            derivatives_dir=tmp_path / "deriv",
            upload_delay_seconds=0.0,
        )
        assert rep_c2.assets_reused == 1
        assert rep_c2.assets_uploaded == 0
        assert state["file_id_reuses"] == 1
        assert len(state["topics_created"]) == 2

        # 4. Rerun everything -> ZERO duplicates, ZERO new uploads, ZERO new topics!
        plan_rerun = build_plan(db=db, config=cfg)
        assert plan_rerun.pending_upload_assets == 0
        assert plan_rerun.duplicate_count == 14
        rep_rerun = execute_migration(
            plan=plan_rerun,
            db=db,
            config=cfg,
            client=client,
            dry_run=False,
            upload_delay_seconds=0.0,
        )
        assert rep_rerun.assets_uploaded == 0
        assert rep_rerun.assets_reused == 0
        assert len(state["topics_created"]) == 2

        # 5. Collection rename preserves topic mapping
        renamed = db.record_collection_rename("Collection One", "Collection One Renamed")
        assert renamed is not None
        assert "Collection One" in renamed.previous_names
        assert db.get_topic(-100123456, renamed.id) is not None


def test_ambiguous_timeout_missing_file_auth_abort_and_resume(tmp_path: Path) -> None:
    archive_root = tmp_path / "instagram-archive"
    col = archive_root / "Migration Test"
    for i in range(1, 4):
        pdir = col / f"post_{i:03d}"
        make_image(pdir / "img.jpg", color=(i * 40, 20, 60))
        (pdir / "metadata.json").write_text(json.dumps({"shortcode": f"P{i}"}), encoding="utf-8")

    # Delete post_003's image AFTER scan to simulate missing file before upload
    cfg = ArchiveConfig(chat_id=-100123456, chat_title="Private Archive", bot_id=999, bot_username="bot")
    db_path = tmp_path / "resume.db"
    summary = scan_archive(archive_root, probe_media=False)

    with ArchiveDB(db_path) as db:
        db.ingest_scan(summary)
        (col / "post_003" / "img.jpg").unlink()

        # Run 1: post_001 succeeds, post_002 hits ambiguous ReadTimeout -> marked uncertain (NOT retried!)
        client1, _ = _make_mock_telegram(timeout_on_call=2)
        plan1 = build_plan(db=db, config=cfg)
        assert plan1.missing_count == 1
        rep1 = execute_migration(
            plan=plan1,
            db=db,
            config=cfg,
            client=client1,
            dry_run=False,
            upload_delay_seconds=0.0,
        )
        assert rep1.assets_uploaded == 1
        assert rep1.assets_uncertain == 1
        assert rep1.assets_skipped == 1  # missing file

        # Resume must skip completed post_001 AND uncertain post_002!
        plan2 = build_plan(db=db, config=cfg)
        assert plan2.pending_upload_assets == 0
        assert plan2.uncertain_count == 1

        # Auth 403 error halts migration immediately
        p4 = col / "post_004"
        make_image(p4 / "img.jpg", color=(220, 220, 10))
        (p4 / "metadata.json").write_text(json.dumps({"shortcode": "P4"}), encoding="utf-8")
        db.ingest_scan(scan_archive(archive_root, probe_media=False))

        client_auth_fail, _ = _make_mock_telegram(auth_fail_on_call=1)
        plan3 = build_plan(db=db, config=cfg)
        rep3 = execute_migration(
            plan=plan3,
            db=db,
            config=cfg,
            client=client_auth_fail,
            dry_run=False,
            upload_delay_seconds=0.0,
        )
        assert rep3.aborted_reason is not None
        assert "403" in rep3.aborted_reason


def test_cli_commands_dry_run_and_manifest_export(tmp_path: Path) -> None:
    archive_root = tmp_path / "instagram-archive"
    p1 = archive_root / "Migration Test" / "post_001"
    make_image(p1 / "photo.jpg")
    (p1 / "metadata.json").write_text(json.dumps({"shortcode": "CLI1", "username": "u1"}), encoding="utf-8")

    db_path = tmp_path / "cli.db"
    cfg_path = tmp_path / "config.json"
    manifest_out = tmp_path / "exported_manifest.json"
    save_config(ArchiveConfig(chat_id=-100123, chat_title="Test Group", bot_id=1, bot_username="testbot"), cfg_path)

    runner = CliRunner()
    base = ["--db", str(db_path), "--config", str(cfg_path)]

    r_scan = runner.invoke(main, [*base, "scan", "--source", str(archive_root)])
    assert r_scan.exit_code == 0, r_scan.output
    assert "Migration" in r_scan.output and "Test" in r_scan.output

    r_cols = runner.invoke(main, [*base, "collections"])
    assert r_cols.exit_code == 0, r_cols.output
    assert "Migration Test" in r_cols.output

    r_map = runner.invoke(main, [*base, "map-topic", "--collection", "Migration Test", "--thread-id", "77"])
    assert r_map.exit_code == 0, r_map.output
    assert "thread_id=77" in r_map.output

    r_plan = runner.invoke(main, [*base, "plan", "--collection", "Migration Test"])
    assert r_plan.exit_code == 0, r_plan.output
    assert "DRY-RUN" in r_plan.output

    r_mig_dry = runner.invoke(main, [*base, "migrate", "--collection", "Migration Test", "--limit", "11", "--dry-run"])
    assert r_mig_dry.exit_code == 0, r_mig_dry.output

    r_status = runner.invoke(main, [*base, "status"])
    assert r_status.exit_code == 0, r_status.output

    r_report = runner.invoke(main, [*base, "report"])
    assert r_report.exit_code == 0, r_report.output

    r_exp = runner.invoke(main, [*base, "export-manifest", "-o", str(manifest_out)])
    assert r_exp.exit_code == 0, r_exp.output
    assert manifest_out.exists()
    exported = json.loads(manifest_out.read_text(encoding="utf-8"))
    assert len(exported["collections"]) == 1
    assert exported["topics"][0]["message_thread_id"] == 77
