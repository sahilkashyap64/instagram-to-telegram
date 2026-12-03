"""SQLite persistence for Instagram collections, posts, assets, Telegram topics, uploads, and runs."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from igarchive.models import ImportedCollection, ScanSummary, UploadState


def _utc_now() -> str:
    return dt.datetime.now(tz=dt.timezone.utc).isoformat()


@dataclass(slots=True)
class CollectionRow:
    id: int
    slug: str
    name: str
    source_dir: str | None
    previous_names: list[str]
    created_at: str
    updated_at: str
    owner_user_id: int | None = None


@dataclass(slots=True)
class BotUserRow:
    user_id: int
    username: str | None
    role: str  # "owner" | "friend"
    chat_id: int | None
    chat_title: str | None
    pending_bind_code: str | None
    enabled: bool
    created_at: str
    updated_at: str


@dataclass(slots=True)
class TopicRow:
    id: int
    chat_id: int
    collection_id: int
    topic_name: str
    message_thread_id: int
    manual_mapping: bool
    created_at: str


@dataclass(slots=True)
class AssetRow:
    id: int
    post_id: int
    carousel_index: int
    media_type: str
    local_path: str
    thumbnail_path: str | None
    sha256: str
    file_size_bytes: int
    width: int | None
    height: int | None
    duration_seconds: float | None
    video_codec: str | None
    audio_codec: str | None
    has_audio: bool | None
    needs_conversion: bool
    needs_remux: bool
    oversized: bool
    missing: bool


@dataclass(slots=True)
class PostRow:
    id: int
    canonical_post_key: str
    shortcode: str | None
    creator_username: str | None
    creator_full_name: str | None
    caption: str
    source_url: str | None
    posted_at: str | None
    saved_at: str | None
    is_carousel: bool


@dataclass(slots=True)
class UploadRow:
    id: int
    collection_id: int
    post_id: int
    asset_id: int
    chat_id: int
    message_thread_id: int | None
    message_id: int | None
    media_group_id: str | None
    file_id: str | None
    file_unique_id: str | None
    state: UploadState
    attempt_count: int
    last_error: str | None
    uploaded_at: str | None


@dataclass(slots=True)
class BotJobRow:
    id: int
    canonical_post_key: str
    canonical_url: str
    source_chat_id: int
    source_message_id: int | None
    source_thread_id: int | None
    target_collection_id: int | None
    state: str
    error_message: str | None
    archived_chat_id: int | None
    archived_thread_id: int | None
    archived_message_id: int | None
    attempt_count: int
    created_at: str
    updated_at: str
    owner_user_id: int | None = None


class ArchiveDB:
    """SQLite database tracking local scans, Telegram topics, uploads, and incremental sync state."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path.expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> ArchiveDB:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS collections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                source_dir TEXT,
                previous_names_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_post_key TEXT NOT NULL UNIQUE,
                shortcode TEXT,
                creator_username TEXT,
                creator_full_name TEXT,
                caption TEXT NOT NULL DEFAULT '',
                source_url TEXT,
                posted_at TEXT,
                saved_at TEXT,
                is_carousel INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS collection_posts (
                collection_id INTEGER NOT NULL REFERENCES collections(id),
                post_id INTEGER NOT NULL REFERENCES posts(id),
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                PRIMARY KEY (collection_id, post_id)
            );

            CREATE TABLE IF NOT EXISTS media_assets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER NOT NULL REFERENCES posts(id),
                carousel_index INTEGER NOT NULL,
                media_type TEXT NOT NULL,
                local_path TEXT NOT NULL,
                thumbnail_path TEXT,
                sha256 TEXT NOT NULL,
                file_size_bytes INTEGER NOT NULL,
                width INTEGER,
                height INTEGER,
                duration_seconds REAL,
                video_codec TEXT,
                audio_codec TEXT,
                has_audio INTEGER,
                needs_conversion INTEGER NOT NULL DEFAULT 0,
                needs_remux INTEGER NOT NULL DEFAULT 0,
                oversized INTEGER NOT NULL DEFAULT 0,
                missing INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(post_id, carousel_index, sha256)
            );

            CREATE INDEX IF NOT EXISTS idx_media_assets_sha256 ON media_assets(sha256);

            CREATE TABLE IF NOT EXISTS telegram_topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                collection_id INTEGER NOT NULL REFERENCES collections(id),
                topic_name TEXT NOT NULL,
                message_thread_id INTEGER NOT NULL,
                manual_mapping INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                UNIQUE(chat_id, collection_id)
            );

            CREATE TABLE IF NOT EXISTS uploads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                collection_id INTEGER NOT NULL REFERENCES collections(id),
                post_id INTEGER NOT NULL REFERENCES posts(id),
                asset_id INTEGER NOT NULL REFERENCES media_assets(id),
                chat_id INTEGER NOT NULL,
                message_thread_id INTEGER,
                message_id INTEGER,
                media_group_id TEXT,
                file_id TEXT,
                file_unique_id TEXT,
                state TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                uploaded_at TEXT,
                updated_at TEXT NOT NULL,
                UNIQUE(chat_id, collection_id, asset_id)
            );

            CREATE INDEX IF NOT EXISTS idx_uploads_state ON uploads(state);
            CREATE INDEX IF NOT EXISTS idx_uploads_file_id ON uploads(file_id);

            CREATE TABLE IF NOT EXISTS migration_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER,
                scope TEXT NOT NULL,
                dry_run INTEGER NOT NULL,
                posts_considered INTEGER NOT NULL,
                assets_uploaded INTEGER NOT NULL,
                assets_reused INTEGER NOT NULL,
                assets_skipped INTEGER NOT NULL,
                assets_failed INTEGER NOT NULL,
                assets_uncertain INTEGER NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS bot_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_user_id INTEGER,
                canonical_post_key TEXT NOT NULL,
                canonical_url TEXT NOT NULL,
                source_chat_id INTEGER NOT NULL,
                source_message_id INTEGER,
                source_thread_id INTEGER,
                target_collection_id INTEGER REFERENCES collections(id),
                state TEXT NOT NULL,
                error_message TEXT,
                archived_chat_id INTEGER,
                archived_thread_id INTEGER,
                archived_message_id INTEGER,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS bot_users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                role TEXT NOT NULL DEFAULT 'friend',
                chat_id INTEGER,
                chat_title TEXT,
                pending_bind_code TEXT,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_bot_jobs_state ON bot_jobs(state);
            CREATE INDEX IF NOT EXISTS idx_bot_jobs_post_key ON bot_jobs(canonical_post_key);
            CREATE INDEX IF NOT EXISTS idx_bot_users_chat_id ON bot_users(chat_id);
            """
        )
        # Backwards-compatible column migrations for existing single-user archive.db files
        self._ensure_column("collections", "owner_user_id", "INTEGER")
        self._ensure_column("bot_jobs", "owner_user_id", "INTEGER")
        self._conn.commit()

    def _ensure_column(self, table: str, column: str, col_type: str) -> None:
        existing_cols = {
            row["name"]
            for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in existing_cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")

    # --- Incremental Scan Sync ---

    def ingest_scan(self, summary: ScanSummary, owner_user_id: int | None = None) -> dict[str, int]:
        """Persist scanned collections, posts, memberships, and media assets incrementally.

        - Never removes previously archived posts or collections when files disappear locally.
        - Records collection renames (same source_dir, new folder name) without breaking topic mappings.
        """
        stats = {"new_collections": 0, "new_posts": 0, "new_memberships": 0, "new_assets": 0}
        for col in summary.collections:
            col_id, is_new_col = self._upsert_collection(col, owner_user_id=owner_user_id)
            if is_new_col:
                stats["new_collections"] += 1

            for post in col.posts:
                post_id, is_new_post = self._upsert_post(post)
                if is_new_post:
                    stats["new_posts"] += 1

                if self._upsert_collection_post(col_id, post_id):
                    stats["new_memberships"] += 1

                for asset in post.assets:
                    if self._upsert_asset(post_id, asset):
                        stats["new_assets"] += 1

        self._conn.commit()
        return stats

    def _upsert_collection(self, col: ImportedCollection, owner_user_id: int | None = None) -> tuple[int, bool]:
        now = _utc_now()
        source_str = str(col.source_dir)

        # If owner_user_id is specified, look up within that user's collections first
        if owner_user_id is not None:
            existing_user_col = self.get_collection(col.name, owner_user_id=owner_user_id, include_legacy_null=False)
            if existing_user_col:
                self._conn.execute(
                    "UPDATE collections SET source_dir = COALESCE(?, source_dir), updated_at = ? WHERE id = ?",
                    (source_str, now, existing_user_col.id),
                )
                return existing_user_col.id, False
            base_slug = f"u{owner_user_id}-{col.slug}"
            slug = base_slug
            suffix = 2
            while self._conn.execute("SELECT 1 FROM collections WHERE slug = ?", (slug,)).fetchone():
                slug = f"{base_slug}-{suffix}"
                suffix += 1
            cur = self._conn.execute(
                """
                INSERT INTO collections (slug, name, source_dir, previous_names_json, owner_user_id, created_at, updated_at)
                VALUES (?, ?, ?, '[]', ?, ?, ?)
                """,
                (slug, col.name, source_str, owner_user_id, now, now),
            )
            return int(cur.lastrowid), True

        # 1. Exact slug match (legacy / primary owner)
        row = self._conn.execute(
            "SELECT id, name, previous_names_json FROM collections WHERE slug = ?",
            (col.slug,),
        ).fetchone()
        if row:
            prev_names: list[str] = json.loads(row["previous_names_json"] or "[]")
            if row["name"] != col.name and row["name"] not in prev_names:
                prev_names.append(row["name"])
            self._conn.execute(
                """
                UPDATE collections
                SET name = ?, source_dir = ?, previous_names_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (col.name, source_str, json.dumps(prev_names, ensure_ascii=False), now, row["id"]),
            )
            return int(row["id"]), False

        # 2. Detect collection rename by matching source_dir if previously imported under another name
        by_dir = self._conn.execute(
            "SELECT id, name, previous_names_json FROM collections WHERE source_dir = ?",
            (source_str,),
        ).fetchone()
        if by_dir:
            prev_names = json.loads(by_dir["previous_names_json"] or "[]")
            if by_dir["name"] != col.name and by_dir["name"] not in prev_names:
                prev_names.append(by_dir["name"])
            self._conn.execute(
                """
                UPDATE collections
                SET slug = ?, name = ?, previous_names_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (col.slug, col.name, json.dumps(prev_names, ensure_ascii=False), now, by_dir["id"]),
            )
            return int(by_dir["id"]), False

        cur = self._conn.execute(
            """
            INSERT INTO collections (slug, name, source_dir, previous_names_json, owner_user_id, created_at, updated_at)
            VALUES (?, ?, ?, '[]', NULL, ?, ?)
            """,
            (col.slug, col.name, source_str, now, now),
        )
        return int(cur.lastrowid), True

    def _upsert_post(self, post) -> tuple[int, bool]:
        now = _utc_now()
        existing = self._conn.execute(
            "SELECT id FROM posts WHERE canonical_post_key = ?",
            (post.canonical_post_key,),
        ).fetchone()
        if existing:
            self._conn.execute(
                """
                UPDATE posts
                SET shortcode = COALESCE(?, shortcode),
                    creator_username = COALESCE(?, creator_username),
                    creator_full_name = COALESCE(?, creator_full_name),
                    caption = CASE WHEN length(?) > length(caption) THEN ? ELSE caption END,
                    source_url = COALESCE(?, source_url),
                    posted_at = COALESCE(?, posted_at),
                    saved_at = COALESCE(?, saved_at),
                    is_carousel = MAX(is_carousel, ?),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    post.shortcode,
                    post.creator_username,
                    post.creator_full_name,
                    post.caption,
                    post.caption,
                    post.source_url,
                    post.posted_at,
                    post.saved_at,
                    1 if post.is_carousel else 0,
                    now,
                    existing["id"],
                ),
            )
            return int(existing["id"]), False

        cur = self._conn.execute(
            """
            INSERT INTO posts (
                canonical_post_key, shortcode, creator_username, creator_full_name,
                caption, source_url, posted_at, saved_at, is_carousel, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                post.canonical_post_key,
                post.shortcode,
                post.creator_username,
                post.creator_full_name,
                post.caption,
                post.source_url,
                post.posted_at,
                post.saved_at,
                1 if post.is_carousel else 0,
                now,
                now,
            ),
        )
        return int(cur.lastrowid), True

    def _upsert_collection_post(self, collection_id: int, post_id: int) -> bool:
        now = _utc_now()
        existing = self._conn.execute(
            "SELECT 1 FROM collection_posts WHERE collection_id = ? AND post_id = ?",
            (collection_id, post_id),
        ).fetchone()
        if existing:
            self._conn.execute(
                "UPDATE collection_posts SET last_seen_at = ? WHERE collection_id = ? AND post_id = ?",
                (now, collection_id, post_id),
            )
            return False
        self._conn.execute(
            """
            INSERT INTO collection_posts (collection_id, post_id, first_seen_at, last_seen_at)
            VALUES (?, ?, ?, ?)
            """,
            (collection_id, post_id, now, now),
        )
        return True

    def _upsert_asset(self, post_id: int, asset) -> bool:
        now = _utc_now()
        probe = asset.probe
        existing = self._conn.execute(
            """
            SELECT id FROM media_assets
            WHERE post_id = ? AND carousel_index = ? AND sha256 = ?
            """,
            (post_id, asset.carousel_index, asset.sha256),
        ).fetchone()

        values = (
            asset.media_type,
            str(asset.local_path),
            str(asset.thumbnail_path) if asset.thumbnail_path else None,
            asset.file_size_bytes,
            probe.width if probe else None,
            probe.height if probe else None,
            probe.duration_seconds if probe else None,
            probe.video_codec if probe else None,
            probe.audio_codec if probe else None,
            (1 if probe.has_audio else 0) if (probe and probe.has_audio is not None) else None,
            1 if (probe and probe.needs_conversion) else 0,
            1 if (probe and probe.needs_remux) else 0,
            1 if (probe and probe.oversized) else 0,
            0,
            now,
        )
        if existing:
            self._conn.execute(
                """
                UPDATE media_assets
                SET media_type = ?, local_path = ?, thumbnail_path = ?, file_size_bytes = ?,
                    width = ?, height = ?, duration_seconds = ?, video_codec = ?, audio_codec = ?,
                    has_audio = ?, needs_conversion = ?, needs_remux = ?, oversized = ?,
                    missing = ?, updated_at = ?
                WHERE id = ?
                """,
                (*values, existing["id"]),
            )
            return False

        self._conn.execute(
            """
            INSERT INTO media_assets (
                post_id, carousel_index, sha256,
                media_type, local_path, thumbnail_path, file_size_bytes,
                width, height, duration_seconds, video_codec, audio_codec,
                has_audio, needs_conversion, needs_remux, oversized, missing,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (post_id, asset.carousel_index, asset.sha256, *values, now),
        )
        return True

    def record_collection_rename(self, old_name: str, new_name: str) -> CollectionRow | None:
        """Record a renamed collection while preserving its collection_id and Telegram topic mapping."""
        col = self.get_collection(old_name)
        if not col:
            return None
        prev = list(col.previous_names)
        if col.name not in prev:
            prev.append(col.name)
        from igarchive.importer import slugify_collection

        self._conn.execute(
            """
            UPDATE collections
            SET name = ?, slug = ?, previous_names_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_name.strip(), slugify_collection(new_name), json.dumps(prev, ensure_ascii=False), _utc_now(), col.id),
        )
        self._conn.commit()
        return self.get_collection_by_id(col.id)

    # --- Query helpers ---

    def list_collections(
        self,
        *,
        owner_user_id: int | None = None,
        include_legacy_null: bool = True,
    ) -> list[CollectionRow]:
        if owner_user_id is not None:
            if include_legacy_null:
                rows = self._conn.execute(
                    """
                    SELECT id, slug, name, source_dir, previous_names_json, created_at, updated_at, owner_user_id
                    FROM collections
                    WHERE owner_user_id = ? OR owner_user_id IS NULL
                    ORDER BY name COLLATE NOCASE
                    """,
                    (owner_user_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, slug, name, source_dir, previous_names_json, created_at, updated_at, owner_user_id
                    FROM collections
                    WHERE owner_user_id = ?
                    ORDER BY name COLLATE NOCASE
                    """,
                    (owner_user_id,),
                ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT id, slug, name, source_dir, previous_names_json, created_at, updated_at, owner_user_id
                FROM collections
                ORDER BY name COLLATE NOCASE
                """
            ).fetchall()
        return [
            CollectionRow(
                id=r["id"],
                slug=r["slug"],
                name=r["name"],
                source_dir=r["source_dir"],
                previous_names=json.loads(r["previous_names_json"] or "[]"),
                created_at=r["created_at"],
                updated_at=r["updated_at"],
                owner_user_id=r["owner_user_id"],
            )
            for r in rows
        ]

    def get_collection(
        self,
        name_or_slug: str,
        *,
        owner_user_id: int | None = None,
        include_legacy_null: bool = True,
    ) -> CollectionRow | None:
        target = name_or_slug.strip().lower()
        for col in self.list_collections(owner_user_id=owner_user_id, include_legacy_null=include_legacy_null):
            if col.name.lower() == target or col.slug.lower() == target:
                return col
            if any(prev.lower() == target for prev in col.previous_names):
                return col
        return None

    def get_collection_by_id(self, collection_id: int) -> CollectionRow | None:
        r = self._conn.execute(
            """
            SELECT id, slug, name, source_dir, previous_names_json, created_at, updated_at, owner_user_id
            FROM collections WHERE id = ?
            """,
            (collection_id,),
        ).fetchone()
        if not r:
            return None
        return CollectionRow(
            id=r["id"],
            slug=r["slug"],
            name=r["name"],
            source_dir=r["source_dir"],
            previous_names=json.loads(r["previous_names_json"] or "[]"),
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            owner_user_id=r["owner_user_id"],
        )

    def get_collection_posts(self, collection_id: int) -> list[tuple[PostRow, list[AssetRow]]]:
        p_rows = self._conn.execute(
            """
            SELECT p.id, p.canonical_post_key, p.shortcode, p.creator_username,
                   p.creator_full_name, p.caption, p.source_url, p.posted_at,
                   p.saved_at, p.is_carousel
            FROM posts p
            JOIN collection_posts cp ON cp.post_id = p.id
            WHERE cp.collection_id = ?
            ORDER BY COALESCE(p.posted_at, ''), p.id ASC
            """,
            (collection_id,),
        ).fetchall()

        result: list[tuple[PostRow, list[AssetRow]]] = []
        for pr in p_rows:
            post = PostRow(
                id=pr["id"],
                canonical_post_key=pr["canonical_post_key"],
                shortcode=pr["shortcode"],
                creator_username=pr["creator_username"],
                creator_full_name=pr["creator_full_name"],
                caption=pr["caption"],
                source_url=pr["source_url"],
                posted_at=pr["posted_at"],
                saved_at=pr["saved_at"],
                is_carousel=bool(pr["is_carousel"]),
            )
            a_rows = self._conn.execute(
                """
                SELECT id, post_id, carousel_index, media_type, local_path, thumbnail_path,
                       sha256, file_size_bytes, width, height, duration_seconds, video_codec,
                       audio_codec, has_audio, needs_conversion, needs_remux, oversized, missing
                FROM media_assets
                WHERE post_id = ?
                ORDER BY carousel_index ASC, id ASC
                """,
                (post.id,),
            ).fetchall()
            assets = [
                AssetRow(
                    id=ar["id"],
                    post_id=ar["post_id"],
                    carousel_index=ar["carousel_index"],
                    media_type=ar["media_type"],
                    local_path=ar["local_path"],
                    thumbnail_path=ar["thumbnail_path"],
                    sha256=ar["sha256"],
                    file_size_bytes=ar["file_size_bytes"],
                    width=ar["width"],
                    height=ar["height"],
                    duration_seconds=ar["duration_seconds"],
                    video_codec=ar["video_codec"],
                    audio_codec=ar["audio_codec"],
                    has_audio=None if ar["has_audio"] is None else bool(ar["has_audio"]),
                    needs_conversion=bool(ar["needs_conversion"]),
                    needs_remux=bool(ar["needs_remux"]),
                    oversized=bool(ar["oversized"]),
                    missing=bool(ar["missing"]),
                )
                for ar in a_rows
            ]
            result.append((post, assets))
        return result

    # --- Telegram topics ---

    def get_topic(self, chat_id: int, collection_id: int) -> TopicRow | None:
        r = self._conn.execute(
            """
            SELECT id, chat_id, collection_id, topic_name, message_thread_id, manual_mapping, created_at
            FROM telegram_topics
            WHERE chat_id = ? AND collection_id = ?
            """,
            (chat_id, collection_id),
        ).fetchone()
        if not r:
            return None
        return TopicRow(
            id=r["id"],
            chat_id=r["chat_id"],
            collection_id=r["collection_id"],
            topic_name=r["topic_name"],
            message_thread_id=r["message_thread_id"],
            manual_mapping=bool(r["manual_mapping"]),
            created_at=r["created_at"],
        )

    def list_topics(self, chat_id: int | None = None) -> list[TopicRow]:
        if chat_id is not None:
            rows = self._conn.execute(
                """
                SELECT id, chat_id, collection_id, topic_name, message_thread_id, manual_mapping, created_at
                FROM telegram_topics WHERE chat_id = ? ORDER BY id ASC
                """,
                (chat_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT id, chat_id, collection_id, topic_name, message_thread_id, manual_mapping, created_at
                FROM telegram_topics ORDER BY id ASC
                """
            ).fetchall()
        return [
            TopicRow(
                id=r["id"],
                chat_id=r["chat_id"],
                collection_id=r["collection_id"],
                topic_name=r["topic_name"],
                message_thread_id=r["message_thread_id"],
                manual_mapping=bool(r["manual_mapping"]),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def save_topic(
        self,
        *,
        chat_id: int,
        collection_id: int,
        topic_name: str,
        message_thread_id: int,
        manual_mapping: bool = False,
    ) -> TopicRow:
        now = _utc_now()
        self._conn.execute(
            """
            INSERT INTO telegram_topics (
                chat_id, collection_id, topic_name, message_thread_id, manual_mapping, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, collection_id) DO UPDATE SET
                topic_name = excluded.topic_name,
                message_thread_id = excluded.message_thread_id,
                manual_mapping = excluded.manual_mapping
            """,
            (chat_id, collection_id, topic_name, message_thread_id, 1 if manual_mapping else 0, now),
        )
        self._conn.commit()
        topic = self.get_topic(chat_id, collection_id)
        assert topic is not None
        return topic

    # --- Uploads & file_id reuse ---

    def get_upload(self, chat_id: int, collection_id: int, asset_id: int) -> UploadRow | None:
        r = self._conn.execute(
            """
            SELECT id, collection_id, post_id, asset_id, chat_id, message_thread_id,
                   message_id, media_group_id, file_id, file_unique_id, state,
                   attempt_count, last_error, uploaded_at
            FROM uploads
            WHERE chat_id = ? AND collection_id = ? AND asset_id = ?
            """,
            (chat_id, collection_id, asset_id),
        ).fetchone()
        if not r:
            return None
        return UploadRow(**dict(r))

    def has_completed_sha256_in_collection(
        self, chat_id: int, collection_id: int, sha256: str
    ) -> UploadRow | None:
        """Prevent uploading duplicate binary content inside the same collection."""
        r = self._conn.execute(
            """
            SELECT u.id, u.collection_id, u.post_id, u.asset_id, u.chat_id, u.message_thread_id,
                   u.message_id, u.media_group_id, u.file_id, u.file_unique_id, u.state,
                   u.attempt_count, u.last_error, u.uploaded_at
            FROM uploads u
            JOIN media_assets a ON a.id = u.asset_id
            WHERE u.chat_id = ? AND u.collection_id = ? AND a.sha256 = ? AND u.state = 'completed'
            LIMIT 1
            """,
            (chat_id, collection_id, sha256),
        ).fetchone()
        return UploadRow(**dict(r)) if r else None

    def find_reusable_file_id(self, chat_id: int, sha256: str, media_type: str) -> tuple[str, str | None] | None:
        """Return an existing Telegram (file_id, file_unique_id) for the same binary & media_type."""
        r = self._conn.execute(
            """
            SELECT u.file_id, u.file_unique_id
            FROM uploads u
            JOIN media_assets a ON a.id = u.asset_id
            WHERE u.chat_id = ? AND a.sha256 = ? AND a.media_type = ?
              AND u.state = 'completed' AND u.file_id IS NOT NULL
            ORDER BY u.id DESC
            LIMIT 1
            """,
            (chat_id, sha256, media_type),
        ).fetchone()
        if not r:
            return None
        return str(r["file_id"]), r["file_unique_id"]

    def upsert_upload_state(
        self,
        *,
        chat_id: int,
        collection_id: int,
        post_id: int,
        asset_id: int,
        state: UploadState,
        message_thread_id: int | None = None,
        message_id: int | None = None,
        media_group_id: str | None = None,
        file_id: str | None = None,
        file_unique_id: str | None = None,
        last_error: str | None = None,
        increment_attempt: bool = False,
    ) -> None:
        now = _utc_now()
        uploaded_at = now if state == "completed" else None
        existing = self.get_upload(chat_id, collection_id, asset_id)
        if existing:
            new_attempts = existing.attempt_count + (1 if increment_attempt else 0)
            self._conn.execute(
                """
                UPDATE uploads
                SET state = ?,
                    message_thread_id = COALESCE(?, message_thread_id),
                    message_id = COALESCE(?, message_id),
                    media_group_id = COALESCE(?, media_group_id),
                    file_id = COALESCE(?, file_id),
                    file_unique_id = COALESCE(?, file_unique_id),
                    last_error = ?,
                    attempt_count = ?,
                    uploaded_at = COALESCE(?, uploaded_at),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    state,
                    message_thread_id,
                    message_id,
                    media_group_id,
                    file_id,
                    file_unique_id,
                    last_error[:1000] if last_error else None,
                    new_attempts,
                    uploaded_at,
                    now,
                    existing.id,
                ),
            )
        else:
            self._conn.execute(
                """
                INSERT INTO uploads (
                    collection_id, post_id, asset_id, chat_id, message_thread_id,
                    message_id, media_group_id, file_id, file_unique_id, state,
                    attempt_count, last_error, uploaded_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    collection_id,
                    post_id,
                    asset_id,
                    chat_id,
                    message_thread_id,
                    message_id,
                    media_group_id,
                    file_id,
                    file_unique_id,
                    state,
                    1 if increment_attempt else 0,
                    last_error[:1000] if last_error else None,
                    uploaded_at,
                    now,
                ),
            )
        self._conn.commit()

    def list_uploads(self, chat_id: int | None = None, state: UploadState | None = None) -> list[UploadRow]:
        clauses: list[str] = []
        params: list[Any] = []
        if chat_id is not None:
            clauses.append("chat_id = ?")
            params.append(chat_id)
        if state is not None:
            clauses.append("state = ?")
            params.append(state)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"""
            SELECT id, collection_id, post_id, asset_id, chat_id, message_thread_id,
                   message_id, media_group_id, file_id, file_unique_id, state,
                   attempt_count, last_error, uploaded_at
            FROM uploads {where}
            ORDER BY id ASC
            """,
            params,
        ).fetchall()
        return [UploadRow(**dict(r)) for r in rows]

    def record_run(
        self,
        *,
        chat_id: int | None,
        scope: str,
        dry_run: bool,
        posts_considered: int,
        assets_uploaded: int,
        assets_reused: int,
        assets_skipped: int,
        assets_failed: int,
        assets_uncertain: int,
        started_at: str,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO migration_runs (
                chat_id, scope, dry_run, posts_considered, assets_uploaded,
                assets_reused, assets_skipped, assets_failed, assets_uncertain,
                started_at, finished_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chat_id,
                scope,
                1 if dry_run else 0,
                posts_considered,
                assets_uploaded,
                assets_reused,
                assets_skipped,
                assets_failed,
                assets_uncertain,
                started_at,
                _utc_now(),
            ),
        )
        self._conn.commit()

    def list_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT id, chat_id, scope, dry_run, posts_considered, assets_uploaded,
                   assets_reused, assets_skipped, assets_failed, assets_uncertain,
                   started_at, finished_at
            FROM migration_runs ORDER BY id DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def export_db_manifest(self) -> dict[str, Any]:
        """Export full SQLite archive state (collections, posts, assets, topics, uploads) as JSON."""
        collections = []
        for col in self.list_collections():
            posts_data = []
            for post, assets in self.get_collection_posts(col.id):
                posts_data.append(
                    {
                        "canonical_post_key": post.canonical_post_key,
                        "shortcode": post.shortcode,
                        "creator_username": post.creator_username,
                        "caption": post.caption,
                        "source_url": post.source_url,
                        "posted_at": post.posted_at,
                        "saved_at": post.saved_at,
                        "is_carousel": post.is_carousel,
                        "assets": [
                            {
                                "id": a.id,
                                "carousel_index": a.carousel_index,
                                "media_type": a.media_type,
                                "local_path": a.local_path,
                                "sha256": a.sha256,
                                "file_size_bytes": a.file_size_bytes,
                                "width": a.width,
                                "height": a.height,
                                "duration_seconds": a.duration_seconds,
                                "has_audio": a.has_audio,
                                "oversized": a.oversized,
                            }
                            for a in assets
                        ],
                    }
                )
            collections.append(
                {
                    "id": col.id,
                    "name": col.name,
                    "slug": col.slug,
                    "source_dir": col.source_dir,
                    "previous_names": col.previous_names,
                    "posts": posts_data,
                }
            )
        return {
            "exported_at": _utc_now(),
            "collections": collections,
            "topics": [
                {
                    "chat_id": t.chat_id,
                    "collection_id": t.collection_id,
                    "topic_name": t.topic_name,
                    "message_thread_id": t.message_thread_id,
                    "manual_mapping": t.manual_mapping,
                }
                for t in self.list_topics()
            ],
            "uploads_summary": self.get_upload_counts(),
        }

    def get_upload_counts(self, chat_id: int | None = None) -> dict[str, int]:
        counts: dict[str, int] = {
            "completed": 0,
            "failed": 0,
            "uncertain": 0,
            "skipped_oversized": 0,
            "skipped_missing": 0,
            "pending": 0,
            "uploading": 0,
        }
        for u in self.list_uploads(chat_id=chat_id):
            counts[u.state] = counts.get(u.state, 0) + 1
        return counts

    # --- Live Bot helpers & persistent job queue ---

    def create_or_get_collection(
        self,
        name: str,
        source_dir: str | None = None,
        *,
        owner_user_id: int | None = None,
        include_legacy_null: bool = True,
    ) -> CollectionRow:
        """Create a collection record (or return existing matching name/slug for that user)."""
        existing = self.get_collection(
            name,
            owner_user_id=owner_user_id,
            include_legacy_null=include_legacy_null,
        )
        if existing:
            return existing
        from igarchive.importer import slugify_collection

        now = _utc_now()
        clean_name = " ".join(name.strip().split())
        raw_slug = slugify_collection(clean_name)
        base_slug = f"u{owner_user_id}-{raw_slug}" if (owner_user_id is not None and not include_legacy_null) else raw_slug
        slug = base_slug
        suffix = 2
        while self._conn.execute("SELECT 1 FROM collections WHERE slug = ?", (slug,)).fetchone():
            slug = f"{base_slug}-{suffix}"
            suffix += 1
        cur = self._conn.execute(
            """
            INSERT INTO collections (slug, name, source_dir, previous_names_json, owner_user_id, created_at, updated_at)
            VALUES (?, ?, ?, '[]', ?, ?, ?)
            """,
            (slug, clean_name, source_dir, owner_user_id, now, now),
        )
        self._conn.commit()
        created = self.get_collection_by_id(int(cur.lastrowid))
        assert created is not None
        return created

    def get_topic_by_thread_id(self, chat_id: int, message_thread_id: int) -> TopicRow | None:
        r = self._conn.execute(
            """
            SELECT id, chat_id, collection_id, topic_name, message_thread_id, manual_mapping, created_at
            FROM telegram_topics
            WHERE chat_id = ? AND message_thread_id = ?
            """,
            (chat_id, message_thread_id),
        ).fetchone()
        if not r:
            return None
        return TopicRow(
            id=r["id"],
            chat_id=r["chat_id"],
            collection_id=r["collection_id"],
            topic_name=r["topic_name"],
            message_thread_id=r["message_thread_id"],
            manual_mapping=bool(r["manual_mapping"]),
            created_at=r["created_at"],
        )

    def find_post_by_key(self, canonical_post_key: str) -> tuple[PostRow, list[AssetRow]] | None:
        pr = self._conn.execute(
            """
            SELECT id, canonical_post_key, shortcode, creator_username, creator_full_name,
                   caption, source_url, posted_at, saved_at, is_carousel
            FROM posts
            WHERE canonical_post_key = ? OR shortcode = ?
            LIMIT 1
            """,
            (canonical_post_key, canonical_post_key),
        ).fetchone()
        if not pr:
            return None
        post = PostRow(
            id=pr["id"],
            canonical_post_key=pr["canonical_post_key"],
            shortcode=pr["shortcode"],
            creator_username=pr["creator_username"],
            creator_full_name=pr["creator_full_name"],
            caption=pr["caption"],
            source_url=pr["source_url"],
            posted_at=pr["posted_at"],
            saved_at=pr["saved_at"],
            is_carousel=bool(pr["is_carousel"]),
        )
        a_rows = self._conn.execute(
            """
            SELECT id, post_id, carousel_index, media_type, local_path, thumbnail_path,
                   sha256, file_size_bytes, width, height, duration_seconds, video_codec,
                   audio_codec, has_audio, needs_conversion, needs_remux, oversized, missing
            FROM media_assets
            WHERE post_id = ?
            ORDER BY carousel_index ASC, id ASC
            """,
            (post.id,),
        ).fetchall()
        assets = [
            AssetRow(
                id=ar["id"],
                post_id=ar["post_id"],
                carousel_index=ar["carousel_index"],
                media_type=ar["media_type"],
                local_path=ar["local_path"],
                thumbnail_path=ar["thumbnail_path"],
                sha256=ar["sha256"],
                file_size_bytes=ar["file_size_bytes"],
                width=ar["width"],
                height=ar["height"],
                duration_seconds=ar["duration_seconds"],
                video_codec=ar["video_codec"],
                audio_codec=ar["audio_codec"],
                has_audio=None if ar["has_audio"] is None else bool(ar["has_audio"]),
                needs_conversion=bool(ar["needs_conversion"]),
                needs_remux=bool(ar["needs_remux"]),
                oversized=bool(ar["oversized"]),
                missing=bool(ar["missing"]),
            )
            for ar in a_rows
        ]
        return post, assets

    def link_post_to_collection(self, collection_id: int, post_id: int) -> bool:
        added = self._upsert_collection_post(collection_id, post_id)
        self._conn.commit()
        return added

    def find_archived_collections_for_post(
        self, chat_id: int, canonical_post_key: str
    ) -> list[dict[str, Any]]:
        """Return collections where this post already has completed Telegram uploads."""
        rows = self._conn.execute(
            """
            SELECT c.id AS collection_id, c.name AS collection_name,
                   u.message_thread_id, MIN(u.message_id) AS first_message_id,
                   COUNT(u.id) AS asset_count
            FROM uploads u
            JOIN posts p ON p.id = u.post_id
            JOIN collections c ON c.id = u.collection_id
            WHERE u.chat_id = ? AND (p.canonical_post_key = ? OR p.shortcode = ?)
              AND u.state = 'completed'
            GROUP BY c.id, c.name, u.message_thread_id
            ORDER BY MIN(u.id) ASC
            """,
            (chat_id, canonical_post_key, canonical_post_key),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_recent_archived(self, chat_id: int, limit: int = 10) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT p.canonical_post_key, p.creator_username, p.caption, p.source_url,
                   c.name AS collection_name, u.message_thread_id,
                   MIN(u.message_id) AS message_id, MAX(u.uploaded_at) AS uploaded_at
            FROM uploads u
            JOIN posts p ON p.id = u.post_id
            JOIN collections c ON c.id = u.collection_id
            WHERE u.chat_id = ? AND u.state = 'completed'
            GROUP BY u.collection_id, u.post_id
            ORDER BY MAX(u.id) DESC
            LIMIT ?
            """,
            (chat_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def search_posts(
        self,
        chat_id: int,
        query: str,
        limit: int = 10,
        *,
        owner_user_id: int | None = None,
        include_legacy_null: bool = True,
    ) -> list[dict[str, Any]]:
        like = f"%{query.strip()}%"
        owner_clause = ""
        params: list[Any] = [chat_id]
        if owner_user_id is not None:
            if include_legacy_null:
                owner_clause = "AND (c.owner_user_id = ? OR c.owner_user_id IS NULL)"
            else:
                owner_clause = "AND c.owner_user_id = ?"
            params.append(owner_user_id)
        params.extend([like, like, like, like, limit])
        rows = self._conn.execute(
            f"""
            SELECT p.canonical_post_key, p.creator_username, p.caption, p.source_url,
                   c.name AS collection_name, u.message_thread_id,
                   MIN(u.message_id) AS message_id
            FROM posts p
            JOIN collection_posts cp ON cp.post_id = p.id
            JOIN collections c ON c.id = cp.collection_id
            LEFT JOIN uploads u ON u.post_id = p.id AND u.collection_id = c.id
                AND u.chat_id = ? AND u.state = 'completed'
            WHERE 1=1 {owner_clause}
              AND (
                   p.caption LIKE ? COLLATE NOCASE
                OR COALESCE(p.creator_username, '') LIKE ? COLLATE NOCASE
                OR COALESCE(p.shortcode, '') LIKE ? COLLATE NOCASE
                OR c.name LIKE ? COLLATE NOCASE
              )
            GROUP BY c.id, p.id
            ORDER BY p.id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def enqueue_bot_job(
        self,
        *,
        canonical_post_key: str,
        canonical_url: str,
        source_chat_id: int,
        source_message_id: int | None = None,
        source_thread_id: int | None = None,
        target_collection_id: int | None = None,
        owner_user_id: int | None = None,
        state: str = "pending",
    ) -> BotJobRow:
        now = _utc_now()
        cur = self._conn.execute(
            """
            INSERT INTO bot_jobs (
                owner_user_id, canonical_post_key, canonical_url, source_chat_id, source_message_id,
                source_thread_id, target_collection_id, state, attempt_count,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                owner_user_id,
                canonical_post_key,
                canonical_url,
                source_chat_id,
                source_message_id,
                source_thread_id,
                target_collection_id,
                state,
                now,
                now,
            ),
        )
        self._conn.commit()
        job = self.get_bot_job(int(cur.lastrowid))
        assert job is not None
        return job

    def get_bot_job(self, job_id: int) -> BotJobRow | None:
        r = self._conn.execute(
            """
            SELECT id, owner_user_id, canonical_post_key, canonical_url, source_chat_id, source_message_id,
                   source_thread_id, target_collection_id, state, error_message,
                   archived_chat_id, archived_thread_id, archived_message_id,
                   attempt_count, created_at, updated_at
            FROM bot_jobs WHERE id = ?
            """,
            (job_id,),
        ).fetchone()
        return BotJobRow(**dict(r)) if r else None

    def update_bot_job(
        self,
        job_id: int,
        *,
        state: str | None = None,
        target_collection_id: int | None = None,
        error_message: str | None = None,
        clear_error: bool = False,
        archived_chat_id: int | None = None,
        archived_thread_id: int | None = None,
        archived_message_id: int | None = None,
        increment_attempt: bool = False,
    ) -> BotJobRow | None:
        existing = self.get_bot_job(job_id)
        if not existing:
            return None
        new_err = None if clear_error else (error_message[:1000] if error_message is not None else existing.error_message)
        self._conn.execute(
            """
            UPDATE bot_jobs
            SET state = COALESCE(?, state),
                target_collection_id = COALESCE(?, target_collection_id),
                error_message = ?,
                archived_chat_id = COALESCE(?, archived_chat_id),
                archived_thread_id = COALESCE(?, archived_thread_id),
                archived_message_id = COALESCE(?, archived_message_id),
                attempt_count = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                state,
                target_collection_id,
                new_err,
                archived_chat_id,
                archived_thread_id,
                archived_message_id,
                existing.attempt_count + (1 if increment_attempt else 0),
                _utc_now(),
                job_id,
            ),
        )
        self._conn.commit()
        return self.get_bot_job(job_id)

    def list_bot_jobs(
        self,
        state: str | None = None,
        limit: int = 25,
        *,
        owner_user_id: int | None = None,
    ) -> list[BotJobRow]:
        clauses: list[str] = []
        params: list[Any] = []
        if state:
            clauses.append("state = ?")
            params.append(state)
        if owner_user_id is not None:
            clauses.append("owner_user_id = ?")
            params.append(owner_user_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "ORDER BY id ASC" if state else "ORDER BY id DESC"
        params.append(limit)
        rows = self._conn.execute(
            f"""
            SELECT id, owner_user_id, canonical_post_key, canonical_url, source_chat_id, source_message_id,
                   source_thread_id, target_collection_id, state, error_message,
                   archived_chat_id, archived_thread_id, archived_message_id,
                   attempt_count, created_at, updated_at
            FROM bot_jobs {where} {order} LIMIT ?
            """,
            params,
        ).fetchall()
        return [BotJobRow(**dict(r)) for r in rows]

    def recover_interrupted_jobs(self) -> dict[str, int]:
        """Recover persistent bot jobs after a restart.

        - `downloading` / `processing` -> safely reset to `pending`.
        - `uploading` -> marked `needs_manual_verification` (never blindly duplicate an in-flight upload!).
        """
        now = _utc_now()
        c1 = self._conn.execute(
            """
            UPDATE bot_jobs
            SET state = 'pending', updated_at = ?
            WHERE state IN ('downloading', 'processing')
            """,
            (now,),
        ).rowcount
        c2 = self._conn.execute(
            """
            UPDATE bot_jobs
            SET state = 'needs_manual_verification',
                error_message = COALESCE(error_message, 'Process restarted during upload; verify in Telegram before retrying.'),
                updated_at = ?
            WHERE state = 'uploading'
            """,
            (now,),
        ).rowcount
        self._conn.commit()
        return {"reset_to_pending": int(c1), "marked_manual_verification": int(c2)}

    def retry_failed_bot_jobs(self, *, owner_user_id: int | None = None) -> int:
        """Re-queue eligible `failed` jobs that have a target collection (never retries needs_manual_verification)."""
        if owner_user_id is not None:
            cur = self._conn.execute(
                """
                UPDATE bot_jobs
                SET state = 'pending', error_message = NULL, updated_at = ?
                WHERE state = 'failed' AND target_collection_id IS NOT NULL AND owner_user_id = ?
                """,
                (_utc_now(), owner_user_id),
            )
        else:
            cur = self._conn.execute(
                """
                UPDATE bot_jobs
                SET state = 'pending', error_message = NULL, updated_at = ?
                WHERE state = 'failed' AND target_collection_id IS NOT NULL
                """,
                (_utc_now(),),
            )
        self._conn.commit()
        return int(cur.rowcount)

    def cancel_bot_job(
        self,
        job_id: int | None = None,
        *,
        owner_user_id: int | None = None,
    ) -> BotJobRow | None:
        """Cancel a specific pending/awaiting job, or the most recent cancellable job."""
        if job_id is not None:
            job = self.get_bot_job(job_id)
            if not job or job.state not in {"pending", "awaiting_collection"}:
                return None
            if owner_user_id is not None and job.owner_user_id not in {None, owner_user_id}:
                return None
            return self.update_bot_job(job.id, state="cancelled")

        if owner_user_id is not None:
            r = self._conn.execute(
                """
                SELECT id FROM bot_jobs
                WHERE state IN ('pending', 'awaiting_collection') AND owner_user_id = ?
                ORDER BY id DESC LIMIT 1
                """,
                (owner_user_id,),
            ).fetchone()
        else:
            r = self._conn.execute(
                """
                SELECT id FROM bot_jobs
                WHERE state IN ('pending', 'awaiting_collection')
                ORDER BY id DESC LIMIT 1
                """
            ).fetchone()
        if not r:
            return None
        return self.update_bot_job(int(r["id"]), state="cancelled")

    def get_bot_job_counts(self, *, owner_user_id: int | None = None) -> dict[str, int]:
        counts: dict[str, int] = {}
        if owner_user_id is not None:
            rows = self._conn.execute(
                "SELECT state, COUNT(*) AS cnt FROM bot_jobs WHERE owner_user_id = ? GROUP BY state",
                (owner_user_id,),
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT state, COUNT(*) AS cnt FROM bot_jobs GROUP BY state").fetchall()
        for r in rows:
            counts[str(r["state"])] = int(r["cnt"])
        return counts

    # --- Multi-friend allowlist & per-user Telegram group bindings ---

    def upsert_bot_user(
        self,
        user_id: int,
        *,
        role: str = "friend",
        username: str | None = None,
        chat_id: int | None = None,
        chat_title: str | None = None,
        enabled: bool = True,
    ) -> BotUserRow:
        now = _utc_now()
        existing = self.get_bot_user(user_id)
        if existing:
            self._conn.execute(
                """
                UPDATE bot_users
                SET role = ?,
                    username = COALESCE(?, username),
                    chat_id = COALESCE(?, chat_id),
                    chat_title = COALESCE(?, chat_title),
                    enabled = ?,
                    updated_at = ?
                WHERE user_id = ?
                """,
                (role, username, chat_id, chat_title, 1 if enabled else 0, now, int(user_id)),
            )
        else:
            self._conn.execute(
                """
                INSERT INTO bot_users (
                    user_id, username, role, chat_id, chat_title,
                    pending_bind_code, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?)
                """,
                (int(user_id), username, role, chat_id, chat_title, 1 if enabled else 0, now, now),
            )
        self._conn.commit()
        user = self.get_bot_user(user_id)
        assert user is not None
        return user

    def get_bot_user(self, user_id: int) -> BotUserRow | None:
        r = self._conn.execute(
            """
            SELECT user_id, username, role, chat_id, chat_title,
                   pending_bind_code, enabled, created_at, updated_at
            FROM bot_users WHERE user_id = ?
            """,
            (int(user_id),),
        ).fetchone()
        if not r:
            return None
        return BotUserRow(
            user_id=r["user_id"],
            username=r["username"],
            role=r["role"],
            chat_id=r["chat_id"],
            chat_title=r["chat_title"],
            pending_bind_code=r["pending_bind_code"],
            enabled=bool(r["enabled"]),
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    def get_bot_user_by_chat_id(self, chat_id: int) -> BotUserRow | None:
        r = self._conn.execute(
            """
            SELECT user_id, username, role, chat_id, chat_title,
                   pending_bind_code, enabled, created_at, updated_at
            FROM bot_users WHERE chat_id = ? AND enabled = 1
            LIMIT 1
            """,
            (int(chat_id),),
        ).fetchone()
        if not r:
            return None
        return BotUserRow(
            user_id=r["user_id"],
            username=r["username"],
            role=r["role"],
            chat_id=r["chat_id"],
            chat_title=r["chat_title"],
            pending_bind_code=r["pending_bind_code"],
            enabled=bool(r["enabled"]),
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    def list_bot_users(self, *, enabled_only: bool = False) -> list[BotUserRow]:
        where = "WHERE enabled = 1" if enabled_only else ""
        rows = self._conn.execute(
            f"""
            SELECT user_id, username, role, chat_id, chat_title,
                   pending_bind_code, enabled, created_at, updated_at
            FROM bot_users {where}
            ORDER BY CASE WHEN role = 'owner' THEN 0 ELSE 1 END, user_id ASC
            """
        ).fetchall()
        return [
            BotUserRow(
                user_id=r["user_id"],
                username=r["username"],
                role=r["role"],
                chat_id=r["chat_id"],
                chat_title=r["chat_title"],
                pending_bind_code=r["pending_bind_code"],
                enabled=bool(r["enabled"]),
                created_at=r["created_at"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ]

    def disable_bot_user(self, user_id: int) -> bool:
        cur = self._conn.execute(
            "UPDATE bot_users SET enabled = 0, pending_bind_code = NULL, updated_at = ? WHERE user_id = ? AND role != 'owner'",
            (_utc_now(), int(user_id)),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def set_user_bind_code(self, user_id: int, code: str) -> BotUserRow | None:
        self._conn.execute(
            "UPDATE bot_users SET pending_bind_code = ?, updated_at = ? WHERE user_id = ? AND enabled = 1",
            (code, _utc_now(), int(user_id)),
        )
        self._conn.commit()
        return self.get_bot_user(user_id)

    def bind_user_chat(self, user_id: int, chat_id: int, chat_title: str) -> BotUserRow | None:
        self._conn.execute(
            """
            UPDATE bot_users
            SET chat_id = ?, chat_title = ?, pending_bind_code = NULL, updated_at = ?
            WHERE user_id = ? AND enabled = 1
            """,
            (int(chat_id), chat_title, _utc_now(), int(user_id)),
        )
        self._conn.commit()
        return self.get_bot_user(user_id)
