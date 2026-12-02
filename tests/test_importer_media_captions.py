"""Tests for multi-adapter folder scanning, metadata parsing, media probing, and captions."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from igarchive.captions import format_post_caption
from igarchive.credentials import SecretStore, redact_secret
from igarchive.importer import export_manifest_dict, scan_archive
from igarchive.media import prepare_photo_for_upload, probe_image, probe_video
from igarchive.telegram import sanitize_topic_name
from tests.helpers import InMemoryKeyring, make_image, make_video, write_instaloader_xz


def test_scan_archive_standard_layout_and_missing_metadata(tmp_path: Path) -> None:
    root = tmp_path / "instagram-archive"
    p1 = root / "UI Inspiration" / "post_001"
    make_image(p1 / "image.jpg", color=(10, 20, 30))
    (p1 / "metadata.json").write_text(
        json.dumps(
            {
                "shortcode": "UI001",
                "username": "design_guru",
                "caption": "Clean glass card layout",
                "source_url": "https://www.instagram.com/p/UI001/",
                "posted_at": "2026-05-01T10:00:00Z",
                "saved_at": "2026-05-02T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    # Missing metadata must NOT prevent valid media files from being imported
    p2 = root / "Fitness 💪" / "post_002"
    make_image(p2 / "photo_only.png", color=(40, 90, 50))

    summary = scan_archive(root, probe_media=True)
    assert len(summary.collections) == 2
    by_name = {c.name: c for c in summary.collections}
    assert "UI Inspiration" in by_name
    assert "Fitness 💪" in by_name

    ui_post = by_name["UI Inspiration"].posts[0]
    assert ui_post.shortcode == "UI001"
    assert ui_post.creator_username == "design_guru"
    assert ui_post.caption == "Clean glass card layout"
    assert ui_post.posted_at == "2026-05-01T10:00:00Z"
    assert ui_post.saved_at == "2026-05-02T12:00:00Z"

    fit_post = by_name["Fitness 💪"].posts[0]
    assert len(fit_post.assets) == 1
    assert fit_post.assets[0].media_type == "photo"

    manifest = export_manifest_dict(summary)
    assert manifest["total_collections"] == 2
    assert manifest["total_posts"] == 2


def test_scan_gallery_dl_webp_and_insta_boards_and_instaloader(tmp_path: Path) -> None:
    # 1. gallery-dl folder with .webp + mixed carousel
    gdl_dir = tmp_path / "Travel Inspo"
    webp_path = make_image(gdl_dir / "ABC1_01.webp", color=(120, 40, 40))
    (gdl_dir / "ABC1_01.webp.json").write_text(
        json.dumps(
            {
                "post_shortcode": "ABC1",
                "post_url": "https://www.instagram.com/p/ABC1/",
                "username": "hindi_creator",
                "description": "जाट 🔱 caption",
                "num": 1,
            }
        ),
        encoding="utf-8",
    )
    make_image(gdl_dir / "CAR9_01.jpg", color=(10, 80, 10))
    (gdl_dir / "CAR9_01.jpg.json").write_text(
        json.dumps({"sidecar_shortcode": "CAR9", "username": "car_user", "description": "Mixed", "num": 1}),
        encoding="utf-8",
    )
    (gdl_dir / "CAR9_02.mp4").write_bytes(b"fake-video-bytes")
    (gdl_dir / "CAR9_02.mp4.json").write_text(
        json.dumps({"sidecar_shortcode": "CAR9", "username": "car_user", "description": "Mixed", "num": 2}),
        encoding="utf-8",
    )

    gdl_summary = scan_archive(gdl_dir, probe_media=False)
    assert len(gdl_summary.collections) == 1
    col = gdl_summary.collections[0]
    assert col.adapter == "gallery-dl"
    assert len(col.posts) == 2
    car_post = next(p for p in col.posts if p.shortcode == "CAR9")
    assert car_post.is_carousel is True
    assert [a.media_type for a in car_post.assets] == ["photo", "video"]

    # WebP derivative conversion leaves original untouched
    webp_probe = probe_image(webp_path)
    assert webp_probe.needs_conversion is True
    deriv = prepare_photo_for_upload(
        webp_path,
        "deadbeef1234567890",
        webp_probe,
        derivatives_dir=tmp_path / "derivatives",
    )
    assert deriv != webp_path
    assert deriv.suffix == ".jpg"
    assert webp_path.exists()

    # 2. insta-boards layout (`data/raw/<slug>/metadata.json` + `<pk>_<idx>.jpg`)
    ib_root = tmp_path / "data"
    ib_col = ib_root / "raw" / "ui-boards"
    ib_col.mkdir(parents=True)
    (ib_col / "metadata.json").write_text(
        json.dumps(
            {
                "collection_name": "UI Boards",
                "fetched_at": "2026-09-01T00:00:00Z",
                "items": [
                    {"item_id": "555111", "source_url": "https://www.instagram.com/p/IB555/", "taken_at": 1735689600}
                ],
            }
        ),
        encoding="utf-8",
    )
    make_image(ib_col / "555111_1.jpg", color=(90, 90, 90))
    make_image(ib_col / "555111_2.jpg", color=(95, 95, 95))
    ib_summary = scan_archive(ib_root, probe_media=False)
    assert ib_summary.collections[0].name == "UI Boards"
    assert ib_summary.collections[0].adapter == "insta-boards"
    assert ib_summary.collections[0].posts[0].shortcode == "IB555"
    assert len(ib_summary.collections[0].posts[0].assets) == 2

    # 3. Instaloader layout (.json.xz + paired video thumbnail)
    il_dir = tmp_path / "Instaloader Col"
    il_dir.mkdir(parents=True)
    (il_dir / "2026-01-01_12-00-00_UTC.mp4").write_bytes(b"mp4-video-1")
    make_image(il_dir / "2026-01-01_12-00-00_UTC.jpg", color=(1, 2, 3))
    write_instaloader_xz(
        il_dir / "2026-01-01_12-00-00_UTC.json.xz",
        caption="Reel from instaloader",
        username="il_creator",
        shortcode="IL001",
    )
    il_summary = scan_archive(il_dir, probe_media=False)
    assert len(il_summary.collections[0].posts) == 1
    assert len(il_summary.collections[0].posts[0].assets) == 1
    assert il_summary.collections[0].posts[0].assets[0].media_type == "video"
    assert il_summary.collections[0].posts[0].assets[0].thumbnail_path is not None


def test_probe_synthetic_ffmpeg_video(tmp_path: Path) -> None:
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        return
    vid = make_video(tmp_path / "reel.mp4", duration=3.0, width=480, height=854, with_audio=True)
    probe = probe_video(vid)
    assert probe.probe_available is True
    assert probe.video_codec == "h264"
    assert probe.audio_codec == "aac"
    assert probe.has_audio is True
    assert probe.width == 480
    assert probe.height == 854
    assert probe.needs_conversion is False
    assert probe.needs_remux is False


def test_caption_formatting_overflow_unicode_and_secret_redaction(tmp_path: Path) -> None:
    long_caption = ("Untrusted *markdown* <script>alert(1)</script> हिंदी 🚀 " * 40).strip()
    formatted = format_post_caption(
        collection_name="Travel Inspo 🔥",
        creator_username="@creator_x",
        original_caption=long_caption,
        source_url="https://www.instagram.com/reel/XYZ/",
    )
    assert len(formatted.media_caption) <= 1024
    assert "Creator: @creator_x" in formatted.media_caption
    assert "Saved collection: Travel Inspo 🔥" in formatted.media_caption
    assert len(formatted.overflow_messages) >= 1
    assert all(len(m) <= 4096 for m in formatted.overflow_messages)

    # Unicode & duplicate topic name handling
    t1 = sanitize_topic_name("🎨 " + ("अ" * 150))
    assert len(t1) <= 128
    t2 = sanitize_topic_name("Poems", existing_names={"Poems"})
    assert t2 == "Poems (2)"

    # Secret redaction & Keychain store
    leaked = "Error calling https://api.telegram.org/bot123456789:AAH_superSecretToken_1234567890/getMe"
    redacted = redact_secret(leaked)
    assert "123456789:AAH_superSecretToken" not in redacted
    assert "<REDACTED_BOT_TOKEN>" in redacted

    store = SecretStore(backend=InMemoryKeyring(), dotenv_path=tmp_path / ".env")
    store.save_bot_token("123456789:AAH_superSecretToken_1234567890")
    tok, src = store.load_bot_token()
    assert tok == "123456789:AAH_superSecretToken_1234567890"
    assert src == "keychain"
