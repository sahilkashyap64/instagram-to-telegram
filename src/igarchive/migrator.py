"""Migration planner, topic manager, and resilient Telegram upload orchestrator."""

from __future__ import annotations

import datetime as dt
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from igarchive.captions import format_post_caption
from igarchive.config import (
    DEFAULT_DERIVATIVES_DIR,
    DEFAULT_UPLOAD_DELAY_SECONDS,
    TELEGRAM_MAX_MEDIA_GROUP_ITEMS,
    ArchiveConfig,
)
from igarchive.credentials import redact_secret
from igarchive.db import ArchiveDB, AssetRow, CollectionRow, PostRow
from igarchive.media import (
    MediaProcessingError,
    prepare_photo_for_upload,
    prepare_video_for_upload,
)
from igarchive.telegram import (
    MediaGroupUploadItem,
    TelegramAmbiguousUploadError,
    TelegramAPIError,
    TelegramAuthError,
    TelegramClient,
    TelegramDestinationError,
    sanitize_topic_name,
)

log = logging.getLogger("igarchive.migrator")


@dataclass(slots=True)
class PlannedPostUpload:
    collection: CollectionRow
    post: PostRow
    assets: list[AssetRow]
    uploadable_assets: list[AssetRow] = field(default_factory=list)
    duplicate_assets: list[AssetRow] = field(default_factory=list)
    oversized_assets: list[AssetRow] = field(default_factory=list)
    missing_assets: list[AssetRow] = field(default_factory=list)
    uncertain_assets: list[AssetRow] = field(default_factory=list)
    reusable_file_ids: dict[int, str] = field(default_factory=dict)  # asset_id -> file_id


@dataclass(slots=True)
class MigrationPlan:
    chat_id: int | None
    chat_title: str | None
    scope: str
    collections: list[CollectionRow] = field(default_factory=list)
    post_plans: list[PlannedPostUpload] = field(default_factory=list)
    total_photos: int = 0
    total_videos: int = 0
    total_carousels: int = 0
    total_bytes: int = 0
    duplicate_count: int = 0
    oversized_count: int = 0
    missing_count: int = 0
    uncertain_count: int = 0
    reusable_count: int = 0

    @property
    def pending_upload_assets(self) -> int:
        return sum(len(p.uploadable_assets) for p in self.post_plans)


@dataclass(slots=True)
class PostExecutionResult:
    collection_name: str
    post_key: str
    status: str  # "uploaded", "reused", "skipped", "failed", "uncertain", "dry_run"
    uploaded_assets: int = 0
    reused_assets: int = 0
    skipped_assets: int = 0
    failed_assets: int = 0
    uncertain_assets: int = 0
    error: str | None = None


@dataclass(slots=True)
class MigrationReport:
    scope: str
    dry_run: bool
    chat_id: int | None
    results: list[PostExecutionResult] = field(default_factory=list)
    aborted_reason: str | None = None
    cancelled: bool = False

    @property
    def assets_uploaded(self) -> int:
        return sum(r.uploaded_assets for r in self.results)

    @property
    def assets_reused(self) -> int:
        return sum(r.reused_assets for r in self.results)

    @property
    def assets_skipped(self) -> int:
        return sum(r.skipped_assets for r in self.results)

    @property
    def assets_failed(self) -> int:
        return sum(r.failed_assets for r in self.results)

    @property
    def assets_uncertain(self) -> int:
        return sum(r.uncertain_assets for r in self.results)


def build_plan(
    *,
    db: ArchiveDB,
    config: ArchiveConfig,
    collection_name: str | None = None,
    collection_id: int | None = None,
    limit: int | None = None,
    only_failed: bool = False,
    compress_oversized: bool = False,
) -> MigrationPlan:
    """Inspect SQLite archive state and disk files to build an accurate preflight plan."""
    if collection_id is not None:
        col = db.get_collection_by_id(collection_id)
        if not col:
            raise ValueError(f"Collection id={collection_id} not found in archive DB.")
        target_collections = [col]
        scope = f"collection:{col.name}"
    elif collection_name:
        col = db.get_collection(collection_name)
        if not col:
            raise ValueError(f"Collection not found in archive DB: '{collection_name}'. Run `scan` first.")
        target_collections = [col]
        scope = f"collection:{col.name}"
    else:
        target_collections = db.list_collections()
        scope = "all"

    plan = MigrationPlan(
        chat_id=config.chat_id,
        chat_title=config.chat_title,
        scope=scope,
        collections=target_collections,
    )
    effective_chat_id = config.chat_id if config.chat_id is not None else 0

    posts_added = 0
    for col in target_collections:
        for post, assets in db.get_collection_posts(col.id):
            if limit is not None and posts_added >= limit:
                break

            pplan = PlannedPostUpload(collection=col, post=post, assets=assets)
            has_failed = False

            for asset in assets:
                existing = db.get_upload(effective_chat_id, col.id, asset.id) if config.chat_id else None
                dup_in_col = (
                    db.has_completed_sha256_in_collection(effective_chat_id, col.id, asset.sha256)
                    if config.chat_id
                    else None
                )

                if existing and existing.state == "failed":
                    has_failed = True

                if (existing and existing.state == "completed") or dup_in_col is not None:
                    pplan.duplicate_assets.append(asset)
                    continue

                if existing and existing.state == "uncertain":
                    pplan.uncertain_assets.append(asset)
                    continue

                # Check if another collection already uploaded this exact binary (file_id reuse!)
                reusable = (
                    db.find_reusable_file_id(effective_chat_id, asset.sha256, asset.media_type)
                    if config.chat_id
                    else None
                )
                if reusable:
                    pplan.reusable_file_ids[asset.id] = reusable[0]
                    pplan.uploadable_assets.append(asset)
                    continue

                local_file = Path(asset.local_path)
                if not local_file.exists() or not local_file.is_file():
                    pplan.missing_assets.append(asset)
                    continue

                if asset.media_type == "video" and asset.file_size_bytes > config.max_video_bytes and not compress_oversized:
                    pplan.oversized_assets.append(asset)
                    continue

                pplan.uploadable_assets.append(asset)

            if only_failed and not has_failed:
                continue

            posts_added += 1
            plan.post_plans.append(pplan)

            if post.is_carousel and pplan.uploadable_assets:
                plan.total_carousels += 1
            for a in pplan.uploadable_assets:
                if a.media_type == "photo":
                    plan.total_photos += 1
                else:
                    plan.total_videos += 1
                if a.id not in pplan.reusable_file_ids:
                    plan.total_bytes += a.file_size_bytes
            plan.duplicate_count += len(pplan.duplicate_assets)
            plan.oversized_count += len(pplan.oversized_assets)
            plan.missing_count += len(pplan.missing_assets)
            plan.uncertain_count += len(pplan.uncertain_assets)
            plan.reusable_count += len(pplan.reusable_file_ids)

    return plan


def ensure_collection_topic(
    *,
    db: ArchiveDB,
    client: TelegramClient,
    chat_id: int,
    collection: CollectionRow,
) -> int:
    """Return existing SQLite-mapped topic thread ID or create a new Telegram Forum Topic."""
    existing = db.get_topic(chat_id, collection.id)
    if existing:
        return existing.message_thread_id

    existing_names = {t.topic_name for t in db.list_topics(chat_id)}
    topic_name = sanitize_topic_name(collection.name, existing_names=existing_names)
    created = client.create_forum_topic(chat_id, topic_name)
    thread_id = int(created["message_thread_id"])
    if thread_id <= 1:
        raise TelegramDestinationError(
            f"Telegram returned invalid message_thread_id={thread_id} for topic '{topic_name}'."
        )
    db.save_topic(
        chat_id=chat_id,
        collection_id=collection.id,
        topic_name=topic_name,
        message_thread_id=thread_id,
        manual_mapping=False,
    )
    return thread_id


def execute_migration(
    *,
    plan: MigrationPlan,
    db: ArchiveDB,
    config: ArchiveConfig,
    client: TelegramClient | None,
    dry_run: bool = True,
    as_document: bool = False,
    compress_oversized: bool = False,
    derivatives_dir: Path = DEFAULT_DERIVATIVES_DIR,
    upload_delay_seconds: float = DEFAULT_UPLOAD_DELAY_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
    on_progress: Callable[[int, int, PostExecutionResult], None] | None = None,
) -> MigrationReport:
    """Run dry-run or live Telegram archive upload with checkpoints and strict destination safety."""
    started_at = dt.datetime.now(tz=dt.timezone.utc).isoformat()
    report = MigrationReport(scope=plan.scope, dry_run=dry_run, chat_id=config.chat_id)
    total_posts = len(plan.post_plans)

    if dry_run:
        for idx, pplan in enumerate(plan.post_plans, start=1):
            res = PostExecutionResult(
                collection_name=pplan.collection.name,
                post_key=pplan.post.canonical_post_key,
                status="skipped" if not pplan.uploadable_assets else "dry_run",
                skipped_assets=(
                    len(pplan.duplicate_assets)
                    + len(pplan.oversized_assets)
                    + len(pplan.missing_assets)
                ),
                uncertain_assets=len(pplan.uncertain_assets),
                reused_assets=len(pplan.reusable_file_ids),
            )
            report.results.append(res)
            if on_progress:
                on_progress(idx, total_posts, res)
        db.record_run(
            chat_id=config.chat_id,
            scope=plan.scope,
            dry_run=True,
            posts_considered=total_posts,
            assets_uploaded=0,
            assets_reused=0,
            assets_skipped=report.assets_skipped,
            assets_failed=0,
            assets_uncertain=report.assets_uncertain,
            started_at=started_at,
        )
        return report

    if client is None or config.chat_id is None:
        raise TelegramDestinationError(
            "Telegram destination is not configured. Run `python -m igarchive setup` first."
        )

    chat_id = config.chat_id
    # Preflight verification: stop immediately if destination group or bot admin rights changed!
    client.verify_private_forum_destination(chat_id, bot_id=config.bot_id)

    try:
        for idx, pplan in enumerate(plan.post_plans, start=1):
            # Record skipped/missing/oversized assets cleanly in SQLite
            for missing_asset in pplan.missing_assets:
                db.upsert_upload_state(
                    chat_id=chat_id,
                    collection_id=pplan.collection.id,
                    post_id=pplan.post.id,
                    asset_id=missing_asset.id,
                    state="skipped_missing",
                    last_error=f"Local file missing: {missing_asset.local_path}",
                )
            for oversized_asset in pplan.oversized_assets:
                db.upsert_upload_state(
                    chat_id=chat_id,
                    collection_id=pplan.collection.id,
                    post_id=pplan.post.id,
                    asset_id=oversized_asset.id,
                    state="skipped_oversized",
                    last_error=(
                        f"File size {oversized_asset.file_size_bytes} exceeds limit {config.max_video_bytes} bytes."
                    ),
                )

            skipped_count = (
                len(pplan.duplicate_assets)
                + len(pplan.missing_assets)
                + len(pplan.oversized_assets)
            )

            if not pplan.uploadable_assets:
                res = PostExecutionResult(
                    collection_name=pplan.collection.name,
                    post_key=pplan.post.canonical_post_key,
                    status="uncertain" if pplan.uncertain_assets else "skipped",
                    skipped_assets=skipped_count,
                    uncertain_assets=len(pplan.uncertain_assets),
                )
                report.results.append(res)
                if on_progress:
                    on_progress(idx, total_posts, res)
                continue

            # Ensure forum topic exists for this collection (never falls back to General)
            thread_id = ensure_collection_topic(
                db=db,
                client=client,
                chat_id=chat_id,
                collection=pplan.collection,
            )

            res = _upload_post_assets(
                db=db,
                config=config,
                client=client,
                chat_id=chat_id,
                thread_id=thread_id,
                pplan=pplan,
                as_document=as_document,
                compress_oversized=compress_oversized,
                derivatives_dir=derivatives_dir,
            )
            res.skipped_assets += skipped_count
            res.uncertain_assets += len(pplan.uncertain_assets)
            report.results.append(res)
            if on_progress:
                on_progress(idx, total_posts, res)

            if upload_delay_seconds > 0 and idx < total_posts:
                sleep_fn(upload_delay_seconds)
    except (TelegramAuthError, TelegramDestinationError) as exc:
        report.aborted_reason = redact_secret(str(exc))
    except KeyboardInterrupt:
        report.cancelled = True
        report.aborted_reason = "Interrupted by user (all completed uploads have been checkpointed in SQLite)."
    finally:
        db.record_run(
            chat_id=chat_id,
            scope=plan.scope,
            dry_run=False,
            posts_considered=len(report.results),
            assets_uploaded=report.assets_uploaded,
            assets_reused=report.assets_reused,
            assets_skipped=report.assets_skipped,
            assets_failed=report.assets_failed,
            assets_uncertain=report.assets_uncertain,
            started_at=started_at,
        )

    return report


def _upload_post_assets(
    *,
    db: ArchiveDB,
    config: ArchiveConfig,
    client: TelegramClient,
    chat_id: int,
    thread_id: int,
    pplan: PlannedPostUpload,
    as_document: bool,
    compress_oversized: bool,
    derivatives_dir: Path,
) -> PostExecutionResult:
    """Upload a single post (single photo, single video, or carousel batched in groups of 10)."""
    assets = pplan.uploadable_assets
    total_batches = (len(assets) + TELEGRAM_MAX_MEDIA_GROUP_ITEMS - 1) // TELEGRAM_MAX_MEDIA_GROUP_ITEMS
    uploaded_new = 0
    reused_count = 0
    failed_count = 0
    uncertain_count = 0
    last_err: str | None = None

    for batch_idx in range(total_batches):
        batch = assets[
            batch_idx * TELEGRAM_MAX_MEDIA_GROUP_ITEMS : (batch_idx + 1) * TELEGRAM_MAX_MEDIA_GROUP_ITEMS
        ]
        batch_note = f"Part {batch_idx + 1}/{total_batches}" if total_batches > 1 else None
        formatted = format_post_caption(
            collection_name=pplan.collection.name,
            creator_username=pplan.post.creator_username,
            original_caption=pplan.post.caption if batch_idx == 0 else "",
            source_url=pplan.post.source_url,
            batch_note=batch_note,
        )

        # Mark uploading checkpoint before mutating call
        for asset in batch:
            db.upsert_upload_state(
                chat_id=chat_id,
                collection_id=pplan.collection.id,
                post_id=pplan.post.id,
                asset_id=asset.id,
                state="uploading",
                message_thread_id=thread_id,
                increment_attempt=True,
            )

        try:
            if len(batch) == 1 or as_document:
                # Single-item upload (or uncompressed document mode)
                for item_i, asset in enumerate(batch):
                    item_caption = formatted.media_caption if item_i == 0 else None
                    reusable_fid = pplan.reusable_file_ids.get(asset.id)
                    if asset.media_type == "photo":
                        if as_document:
                            up_res = client.send_document(
                                chat_id=chat_id,
                                message_thread_id=thread_id,
                                file_path=None if reusable_fid else Path(asset.local_path),
                                file_id=reusable_fid,
                                caption=item_caption,
                            )
                        else:
                            upload_path = (
                                None
                                if reusable_fid
                                else prepare_photo_for_upload(
                                    Path(asset.local_path),
                                    asset.sha256,
                                    None,
                                    as_document=False,
                                    derivatives_dir=derivatives_dir,
                                )
                            )
                            up_res = client.send_photo(
                                chat_id=chat_id,
                                message_thread_id=thread_id,
                                photo_path=upload_path,
                                file_id=reusable_fid,
                                caption=item_caption,
                            )
                    else:
                        if reusable_fid:
                            up_res = client.send_video(
                                chat_id=chat_id,
                                message_thread_id=thread_id,
                                file_id=reusable_fid,
                                caption=item_caption,
                                width=asset.width,
                                height=asset.height,
                                duration=int(round(asset.duration_seconds)) if asset.duration_seconds else None,
                                supports_streaming=True,
                            )
                        else:
                            vid_path, vprobe = prepare_video_for_upload(
                                Path(asset.local_path),
                                asset.sha256,
                                None,
                                max_video_bytes=config.max_video_bytes,
                                compress_oversized=compress_oversized,
                                derivatives_dir=derivatives_dir,
                            )
                            up_res = client.send_video(
                                chat_id=chat_id,
                                message_thread_id=thread_id,
                                video_path=vid_path,
                                caption=item_caption,
                                width=(vprobe.width if vprobe else None) or asset.width,
                                height=(vprobe.height if vprobe else None) or asset.height,
                                duration=(
                                    int(round(vprobe.duration_seconds))
                                    if vprobe and vprobe.duration_seconds
                                    else (int(round(asset.duration_seconds)) if asset.duration_seconds else None)
                                ),
                                supports_streaming=True,
                            )

                    db.upsert_upload_state(
                        chat_id=chat_id,
                        collection_id=pplan.collection.id,
                        post_id=pplan.post.id,
                        asset_id=asset.id,
                        state="completed",
                        message_thread_id=thread_id,
                        message_id=up_res.message_id,
                        file_id=up_res.file_id or reusable_fid,
                        file_unique_id=up_res.file_unique_id,
                    )
                    if reusable_fid:
                        reused_count += 1
                    else:
                        uploaded_new += 1
            else:
                # Carousel upload via sendMediaGroup (supports mixed photos + videos)
                group_items: list[MediaGroupUploadItem] = []
                for item_i, asset in enumerate(batch):
                    item_caption = formatted.media_caption if item_i == 0 else None
                    reusable_fid = pplan.reusable_file_ids.get(asset.id)
                    if asset.media_type == "photo":
                        up_path = (
                            None
                            if reusable_fid
                            else prepare_photo_for_upload(
                                Path(asset.local_path),
                                asset.sha256,
                                None,
                                as_document=False,
                                derivatives_dir=derivatives_dir,
                            )
                        )
                        group_items.append(
                            MediaGroupUploadItem(
                                media_type="photo",
                                file_path=up_path,
                                file_id=reusable_fid,
                                caption=item_caption,
                            )
                        )
                    else:
                        if reusable_fid:
                            group_items.append(
                                MediaGroupUploadItem(
                                    media_type="video",
                                    file_id=reusable_fid,
                                    caption=item_caption,
                                    width=asset.width,
                                    height=asset.height,
                                    duration=int(round(asset.duration_seconds)) if asset.duration_seconds else None,
                                    supports_streaming=True,
                                )
                            )
                        else:
                            vid_path, vprobe = prepare_video_for_upload(
                                Path(asset.local_path),
                                asset.sha256,
                                None,
                                max_video_bytes=config.max_video_bytes,
                                compress_oversized=compress_oversized,
                                derivatives_dir=derivatives_dir,
                            )
                            group_items.append(
                                MediaGroupUploadItem(
                                    media_type="video",
                                    file_path=vid_path,
                                    caption=item_caption,
                                    width=(vprobe.width if vprobe else None) or asset.width,
                                    height=(vprobe.height if vprobe else None) or asset.height,
                                    duration=(
                                        int(round(vprobe.duration_seconds))
                                        if vprobe and vprobe.duration_seconds
                                        else (int(round(asset.duration_seconds)) if asset.duration_seconds else None)
                                    ),
                                    supports_streaming=True,
                                )
                            )

                sent_list = client.send_media_group(
                    chat_id=chat_id,
                    message_thread_id=thread_id,
                    items=group_items,
                )
                for asset, sent in zip(batch, sent_list, strict=False):
                    reusable_fid = pplan.reusable_file_ids.get(asset.id)
                    db.upsert_upload_state(
                        chat_id=chat_id,
                        collection_id=pplan.collection.id,
                        post_id=pplan.post.id,
                        asset_id=asset.id,
                        state="completed",
                        message_thread_id=thread_id,
                        message_id=sent.message_id,
                        media_group_id=sent.media_group_id,
                        file_id=sent.file_id or reusable_fid,
                        file_unique_id=sent.file_unique_id,
                    )
                    if reusable_fid:
                        reused_count += 1
                    else:
                        uploaded_new += 1

            # Send overflow caption message(s) into the exact same topic if caption exceeded 1024 chars
            for overflow_msg in formatted.overflow_messages:
                client.send_message(chat_id=chat_id, message_thread_id=thread_id, text=overflow_msg)

        except (TelegramAuthError, TelegramDestinationError):
            # Re-raise fatal permission/destination errors to halt migration immediately
            for asset in batch:
                db.upsert_upload_state(
                    chat_id=chat_id,
                    collection_id=pplan.collection.id,
                    post_id=pplan.post.id,
                    asset_id=asset.id,
                    state="failed",
                    message_thread_id=thread_id,
                    last_error="Halted due to authorization or destination error.",
                )
            raise
        except TelegramAmbiguousUploadError as exc:
            # Uncertain outcome: do NOT blindly retry!
            last_err = redact_secret(str(exc))
            for asset in batch:
                db.upsert_upload_state(
                    chat_id=chat_id,
                    collection_id=pplan.collection.id,
                    post_id=pplan.post.id,
                    asset_id=asset.id,
                    state="uncertain",
                    message_thread_id=thread_id,
                    last_error=last_err,
                )
                uncertain_count += 1
        except (TelegramAPIError, MediaProcessingError, OSError) as exc:
            last_err = redact_secret(str(exc))
            for asset in batch:
                db.upsert_upload_state(
                    chat_id=chat_id,
                    collection_id=pplan.collection.id,
                    post_id=pplan.post.id,
                    asset_id=asset.id,
                    state="failed",
                    message_thread_id=thread_id,
                    last_error=last_err,
                )
                failed_count += 1

    if uncertain_count:
        status = "uncertain"
    elif failed_count:
        status = "failed"
    elif reused_count and not uploaded_new:
        status = "reused"
    else:
        status = "uploaded"

    return PostExecutionResult(
        collection_name=pplan.collection.name,
        post_key=pplan.post.canonical_post_key,
        status=status,
        uploaded_assets=uploaded_new,
        reused_assets=reused_count,
        failed_assets=failed_count,
        uncertain_assets=uncertain_count,
        error=last_err,
    )
