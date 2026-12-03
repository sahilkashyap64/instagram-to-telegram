"""CLI entrypoint for `python -m igarchive`."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import click
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from igarchive import __version__
from igarchive.bot import ArchiveBot
from igarchive.config import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_DATA_DIR,
    DEFAULT_DB_PATH,
    DEFAULT_DERIVATIVES_DIR,
    DEFAULT_LOG_PATH,
    DEFAULT_TELEGRAM_API_BASE,
    DEFAULT_UPLOAD_DELAY_SECONDS,
    load_config,
    save_config,
)
from igarchive.credentials import SecretStore, redact_secret
from igarchive.db import ArchiveDB
from igarchive.downloader import GalleryDLDownloader
from igarchive.importer import export_manifest_dict, scan_archive
from igarchive.migrator import (
    MigrationPlan,
    MigrationReport,
    PostExecutionResult,
    build_plan,
    execute_migration,
)
from igarchive.setup_wizard import run_setup_wizard
from igarchive.telegram import TelegramAPIError, TelegramClient

console = Console()


class _TokenRedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secret(record.msg)
        if record.args:
            record.args = tuple(
                redact_secret(a) if isinstance(a, str) else a for a in record.args
            )
        return True


def _configure_logging(log_path: Path = DEFAULT_LOG_PATH) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    root_logger = logging.getLogger("igarchive")
    if root_logger.handlers:
        return
    root_logger.setLevel(logging.INFO)
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    handler.addFilter(_TokenRedactingFilter())
    root_logger.addHandler(handler)


def _format_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.2f} MB"


@click.group()
@click.version_option(version=__version__, prog_name="igarchive")
@click.option(
    "--db",
    "db_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=DEFAULT_DB_PATH,
    show_default=True,
    help="Path to SQLite migration database.",
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=DEFAULT_CONFIG_PATH,
    show_default=True,
    help="Path to local non-secret configuration JSON.",
)
@click.pass_context
def main(ctx: click.Context, db_path: Path, config_path: Path) -> None:
    """Archive locally downloaded Instagram saved collections into a private Telegram forum supergroup."""
    _configure_logging()
    ctx.ensure_object(dict)
    ctx.obj["db_path"] = db_path
    ctx.obj["config_path"] = config_path


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------


@main.command()
@click.option(
    "--api-base-url",
    default=DEFAULT_TELEGRAM_API_BASE,
    show_default=True,
    help="Telegram Bot API base URL (override only if running the official local Bot API server).",
)
@click.pass_context
def setup(ctx: click.Context, api_base_url: str) -> None:
    """Interactive setup wizard to bind your bot to a private Telegram forum supergroup."""
    run_setup_wizard(
        console=console,
        config_path=ctx.obj["config_path"],
        api_base_url=api_base_url,
    )


# ---------------------------------------------------------------------------
# scan
# ---------------------------------------------------------------------------


@main.command()
@click.option(
    "--source",
    "source_dir",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    required=True,
    help="Path to downloaded Instagram archive root or single collection folder.",
)
@click.option(
    "--manifest",
    "manifest_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Optional path to write a JSON manifest of discovered collections and media.",
)
@click.option(
    "--no-probe",
    is_flag=True,
    default=False,
    help="Skip Pillow/ffprobe media inspection.",
)
@click.pass_context
def scan(ctx: click.Context, source_dir: Path, manifest_path: Path | None, no_probe: bool) -> None:
    """Scan local downloaded Instagram media and update the SQLite archive database."""
    cfg = load_config(ctx.obj["config_path"])
    summary = scan_archive(
        source_dir,
        probe_media=not no_probe,
        max_photo_bytes=cfg.max_photo_bytes,
        max_video_bytes=cfg.max_video_bytes,
    )

    with ArchiveDB(ctx.obj["db_path"]) as db:
        delta = db.ingest_scan(summary)

    cfg.source_dir = str(source_dir.expanduser().resolve())
    save_config(cfg, ctx.obj["config_path"])

    if manifest_path is not None:
        out = manifest_path.expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(export_manifest_dict(summary), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        console.print(f"[green]Manifest written to {out}[/green]")

    table = Table(title=f"Scanned Archive: {summary.source_root}")
    table.add_column("Collection", min_width=14, overflow="fold")
    table.add_column("Adapter", no_wrap=True)
    table.add_column("Posts", justify="right")
    table.add_column("Photos", justify="right")
    table.add_column("Videos", justify="right")
    table.add_column("Carousels", justify="right")
    table.add_column("Size", justify="right")
    table.add_column("Warnings", justify="right")

    for col in summary.collections:
        table.add_row(
            col.name,
            col.adapter,
            str(len(col.posts)),
            str(col.total_photos),
            str(col.total_videos),
            str(col.total_carousels),
            _format_mb(col.total_bytes),
            str(len(col.warnings)),
        )
    console.print(table)
    console.print(
        f"Incremental DB update: +{delta['new_collections']} collection(s), "
        f"+{delta['new_posts']} post(s), +{delta['new_memberships']} membership(s), "
        f"+{delta['new_assets']} asset(s)."
    )
    for col in summary.collections:
        if col.unsupported_files:
            console.print(f"[yellow]{col.name}: {len(col.unsupported_files)} unsupported file(s) ignored.[/yellow]")
        if col.warnings:
            console.print(f"[yellow]{col.name} warnings ({len(col.warnings)}):[/yellow]")
            for w in col.warnings[:10]:
                console.print(f"  - {w}")
            if len(col.warnings) > 10:
                console.print(f"  … and {len(col.warnings) - 10} more")


# ---------------------------------------------------------------------------
# collections & map-topic
# ---------------------------------------------------------------------------


@main.command()
@click.pass_context
def collections(ctx: click.Context) -> None:
    """List discovered Instagram collections and their mapped Telegram Forum Topics."""
    cfg = load_config(ctx.obj["config_path"])
    with ArchiveDB(ctx.obj["db_path"]) as db:
        cols = db.list_collections()
        if not cols:
            console.print("[yellow]No collections indexed yet. Run `python -m igarchive scan --source <dir>`.[/yellow]")
            return

        table = Table(title="Indexed Instagram Collections")
        table.add_column("ID", justify="right", style="dim")
        table.add_column("Collection")
        table.add_column("Posts", justify="right")
        table.add_column("Telegram Topic")
        table.add_column("Thread ID", justify="right")
        table.add_column("Previous Names")

        for col in cols:
            posts = db.get_collection_posts(col.id)
            topic = db.get_topic(cfg.chat_id, col.id) if cfg.chat_id is not None else None
            table.add_row(
                str(col.id),
                col.name,
                str(len(posts)),
                topic.topic_name if topic else "[dim]not created yet[/dim]",
                str(topic.message_thread_id) if topic else "-",
                ", ".join(col.previous_names) if col.previous_names else "-",
            )
        console.print(table)


@main.command("map-topic")
@click.option("--collection", "collection_name", required=True, help="Indexed collection name or slug.")
@click.option("--thread-id", type=int, required=True, help="Existing Telegram forum message_thread_id (> 1).")
@click.option("--topic-name", default=None, help="Display name of the existing Telegram topic.")
@click.pass_context
def map_topic(ctx: click.Context, collection_name: str, thread_id: int, topic_name: str | None) -> None:
    """Manually map an Instagram collection to an existing Telegram Forum Topic."""
    if thread_id <= 1:
        raise click.ClickException("thread-id must be > 1 (cannot map archive collections to the General topic).")
    cfg = load_config(ctx.obj["config_path"])
    if cfg.chat_id is None:
        raise click.ClickException("Destination group not configured. Run `python -m igarchive setup` first.")

    with ArchiveDB(ctx.obj["db_path"]) as db:
        col = db.get_collection(collection_name)
        if not col:
            raise click.ClickException(f"Collection '{collection_name}' not found in DB. Run `scan` first.")
        saved = db.save_topic(
            chat_id=cfg.chat_id,
            collection_id=col.id,
            topic_name=topic_name or col.name,
            message_thread_id=thread_id,
            manual_mapping=True,
        )
    console.print(
        f"[green]Mapped collection '{col.name}' -> Telegram topic '{saved.topic_name}' (thread_id={saved.message_thread_id}).[/green]"
    )


# ---------------------------------------------------------------------------
# plan, migrate, resume, retry-failed
# ---------------------------------------------------------------------------


@main.command()
@click.option("--collection", "collection_name", default=None, help="Plan a specific collection.")
@click.option("--all", "all_collections", is_flag=True, default=False, help="Plan all indexed collections.")
@click.option("--limit", type=int, default=None, help="Maximum number of posts to include.")
@click.option("--compress-oversized", is_flag=True, default=False, help="Include oversized videos via FFmpeg compression.")
@click.pass_context
def plan(
    ctx: click.Context,
    collection_name: str | None,
    all_collections: bool,
    limit: int | None,
    compress_oversized: bool,
) -> None:
    """Preview what would be uploaded (read-only)."""
    if not collection_name and not all_collections:
        all_collections = True
    cfg = load_config(ctx.obj["config_path"])
    with ArchiveDB(ctx.obj["db_path"]) as db:
        try:
            mplan = build_plan(
                db=db,
                config=cfg,
                collection_name=collection_name,
                limit=limit,
                compress_oversized=compress_oversized,
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    _render_plan_panel(mplan, dry_run=True)


@main.command()
@click.option("--collection", "collection_name", default=None, help="Migrate one named collection.")
@click.option("--all", "all_collections", is_flag=True, default=False, help="Migrate all indexed collections.")
@click.option("--limit", type=int, default=None, help="Limit number of posts to process.")
@click.option("--dry-run", "dry_run_flag", is_flag=True, default=False, help="Explicit dry-run (default behavior).")
@click.option("--execute", is_flag=True, default=False, help="Perform live Telegram uploads (requires confirmation).")
@click.option("--yes", is_flag=True, default=False, help="Skip interactive confirmation when --execute is passed.")
@click.option("--as-document", is_flag=True, default=False, help="Upload images via sendDocument (uncompressed original quality).")
@click.option("--compress-oversized", is_flag=True, default=False, help="Compress oversized videos into a separate FFmpeg copy.")
@click.option("--delay", type=float, default=DEFAULT_UPLOAD_DELAY_SECONDS, show_default=True, help="Seconds to wait between posts.")
@click.pass_context
def migrate(
    ctx: click.Context,
    collection_name: str | None,
    all_collections: bool,
    limit: int | None,
    dry_run_flag: bool,
    execute: bool,
    yes: bool,
    as_document: bool,
    compress_oversized: bool,
    delay: float,
) -> None:
    """Migrate scanned Instagram collections to Telegram Forum Topics (defaults to dry-run)."""
    if dry_run_flag and execute:
        raise click.ClickException("Cannot pass both --dry-run and --execute.")
    if not collection_name and not all_collections:
        raise click.ClickException("Specify either --collection <name> or --all.")

    _run_migration_command(
        ctx=ctx,
        collection_name=collection_name,
        limit=limit,
        only_failed=False,
        execute=execute,
        yes=yes,
        as_document=as_document,
        compress_oversized=compress_oversized,
        delay=delay,
    )


@main.command()
@click.option("--collection", "collection_name", default=None, help="Resume a specific collection (default: all).")
@click.option("--limit", type=int, default=None, help="Maximum posts to process.")
@click.option("--execute", is_flag=True, default=False, help="Perform live upload resume (default is dry-run).")
@click.option("--yes", is_flag=True, default=False, help="Skip confirmation prompt when --execute is passed.")
@click.option("--as-document", is_flag=True, default=False)
@click.option("--compress-oversized", is_flag=True, default=False)
@click.option("--delay", type=float, default=DEFAULT_UPLOAD_DELAY_SECONDS, show_default=True)
@click.pass_context
def resume(
    ctx: click.Context,
    collection_name: str | None,
    limit: int | None,
    execute: bool,
    yes: bool,
    as_document: bool,
    compress_oversized: bool,
    delay: float,
) -> None:
    """Resume pending/incomplete archive uploads (skips completed and uncertain items)."""
    _run_migration_command(
        ctx=ctx,
        collection_name=collection_name,
        limit=limit,
        only_failed=False,
        execute=execute,
        yes=yes,
        as_document=as_document,
        compress_oversized=compress_oversized,
        delay=delay,
    )


@main.command("retry-failed")
@click.option("--collection", "collection_name", default=None, help="Retry failed uploads for a specific collection.")
@click.option("--limit", type=int, default=None)
@click.option("--execute", is_flag=True, default=False, help="Perform live retries (default is dry-run).")
@click.option("--yes", is_flag=True, default=False)
@click.option("--as-document", is_flag=True, default=False)
@click.option("--compress-oversized", is_flag=True, default=False)
@click.option("--delay", type=float, default=DEFAULT_UPLOAD_DELAY_SECONDS, show_default=True)
@click.pass_context
def retry_failed(
    ctx: click.Context,
    collection_name: str | None,
    limit: int | None,
    execute: bool,
    yes: bool,
    as_document: bool,
    compress_oversized: bool,
    delay: float,
) -> None:
    """Retry only previously failed uploads (never auto-retries uncertain outcomes)."""
    _run_migration_command(
        ctx=ctx,
        collection_name=collection_name,
        limit=limit,
        only_failed=True,
        execute=execute,
        yes=yes,
        as_document=as_document,
        compress_oversized=compress_oversized,
        delay=delay,
    )


def _run_migration_command(
    *,
    ctx: click.Context,
    collection_name: str | None,
    limit: int | None,
    only_failed: bool,
    execute: bool,
    yes: bool,
    as_document: bool,
    compress_oversized: bool,
    delay: float,
) -> None:
    cfg = load_config(ctx.obj["config_path"])
    dry_run = not execute

    with ArchiveDB(ctx.obj["db_path"]) as db:
        try:
            mplan = build_plan(
                db=db,
                config=cfg,
                collection_name=collection_name,
                limit=limit,
                only_failed=only_failed,
                compress_oversized=compress_oversized,
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc

        _render_plan_panel(mplan, dry_run=dry_run)

        if dry_run:
            report = execute_migration(
                plan=mplan,
                db=db,
                config=cfg,
                client=None,
                dry_run=True,
            )
            _render_report_summary(report)
            return

        if not cfg.is_configured or cfg.chat_id is None:
            raise click.ClickException(
                "Telegram destination is not configured. Run `python -m igarchive setup` first."
            )

        token, _ = SecretStore().load_bot_token()
        if not token:
            raise click.ClickException(
                "Telegram bot token not found in macOS Keychain or environment. Run `python -m igarchive setup`."
            )

        if mplan.pending_upload_assets == 0:
            console.print("[green]Nothing new to upload (all items are already archived, skipped, or uncertain).[/green]")
            return

        if not yes:
            console.print(
                Panel(
                    f"Destination: [bold]{cfg.chat_title}[/bold] (chat_id={cfg.chat_id})\n"
                    f"Assets to archive: [bold]{mplan.pending_upload_assets}[/bold] "
                    f"({mplan.total_photos} photo(s), {mplan.total_videos} video(s), {mplan.reusable_count} file_id reuse(s))\n"
                    f"Estimated upload size: [bold]{_format_mb(mplan.total_bytes)}[/bold]\n"
                    "Only archive media you own or have permission to store in your private Telegram group.",
                    title="Confirm Live Telegram Upload",
                    border_style="red",
                    expand=False,
                )
            )
            if not click.confirm("Proceed with live Telegram upload?", default=False):
                console.print("[yellow]Upload cancelled by user. No Telegram messages were sent.[/yellow]")
                return

        def _on_progress(idx: int, total: int, res: PostExecutionResult) -> None:
            badge_map = {
                "uploaded": "[green]UPLOADED[/green]",
                "reused": "[cyan]REUSED file_id[/cyan]",
                "skipped": "[dim]SKIPPED[/dim]",
                "uncertain": "[yellow]UNCERTAIN[/yellow]",
                "failed": "[red]FAILED[/red]",
                "dry_run": "[dim]DRY-RUN[/dim]",
            }
            badge = badge_map.get(res.status, res.status)
            suffix = f" ({res.error})" if res.error else ""
            console.print(f"  [{idx}/{total}] {badge} [{res.collection_name}] {res.post_key}{suffix}")

        with TelegramClient(
            token,
            api_base_url=cfg.api_base_url,
            allowed_chat_id=cfg.chat_id,
        ) as client:
            try:
                report = execute_migration(
                    plan=mplan,
                    db=db,
                    config=cfg,
                    client=client,
                    dry_run=False,
                    as_document=as_document,
                    compress_oversized=compress_oversized,
                    derivatives_dir=DEFAULT_DERIVATIVES_DIR,
                    upload_delay_seconds=delay,
                    on_progress=_on_progress,
                )
            except TelegramAPIError as exc:
                raise click.ClickException(str(exc)) from exc

        _render_report_summary(report)
        if report.aborted_reason:
            raise click.ClickException(report.aborted_reason)


def _render_plan_panel(mplan: MigrationPlan, dry_run: bool) -> None:
    mode = "[bold yellow]DRY-RUN[/bold yellow]" if dry_run else "[bold red]LIVE EXECUTION[/bold red]"
    dest = (
        f"{mplan.chat_title} (chat_id={mplan.chat_id})"
        if mplan.chat_id is not None
        else "[yellow]not configured (run `setup`)[/yellow]"
    )
    body = (
        f"Mode: {mode}\n"
        f"Destination group: {dest}\n"
        f"Collections: [bold]{len(mplan.collections)}[/bold] | Posts considered: [bold]{len(mplan.post_plans)}[/bold]\n"
        f"To upload: [bold]{mplan.total_photos}[/bold] photo(s), [bold]{mplan.total_videos}[/bold] video(s), "
        f"[bold]{mplan.total_carousels}[/bold] carousel(s) ({mplan.reusable_count} via file_id reuse)\n"
        f"Total binary upload size: [bold]{_format_mb(mplan.total_bytes)}[/bold]\n"
        f"Duplicates skipped: {mplan.duplicate_count} | Oversized: {mplan.oversized_count} | "
        f"Missing: {mplan.missing_count} | Uncertain (needs verification): {mplan.uncertain_count}"
    )
    console.print(Panel(body, title="Migration Plan", expand=False))


def _render_report_summary(report: MigrationReport) -> None:
    mode = "Dry-Run" if report.dry_run else "Live Migration"
    console.print(
        f"[bold]{mode} Summary[/bold]: uploaded={report.assets_uploaded}, "
        f"reused_file_id={report.assets_reused}, skipped={report.assets_skipped}, "
        f"failed={report.assets_failed}, uncertain={report.assets_uncertain}"
    )


# ---------------------------------------------------------------------------
# status, report, export-manifest
# ---------------------------------------------------------------------------


@main.command()
@click.pass_context
def status(ctx: click.Context) -> None:
    """Show current Telegram configuration, topic mappings, and upload counts."""
    cfg = load_config(ctx.obj["config_path"])
    token, source = SecretStore().load_bot_token()

    console.print(
        Panel(
            f"Destination Group: {cfg.chat_title or '<unconfigured>'} (chat_id={cfg.chat_id})\n"
            f"Bot: @{cfg.bot_username or '<unconfigured>'} (token source: {source})\n"
            f"API Base: {cfg.api_base_url} (max video: {_format_mb(cfg.max_video_bytes)})\n"
            f"Last Scanned Source: {cfg.source_dir or '<none>'}",
            title="igarchive Status",
            expand=False,
        )
    )

    if not Path(ctx.obj["db_path"]).expanduser().exists():
        console.print("[yellow]No SQLite database found yet. Run `scan` first.[/yellow]")
        return

    with ArchiveDB(ctx.obj["db_path"]) as db:
        counts = db.get_upload_counts(chat_id=cfg.chat_id)
        topics = db.list_topics(chat_id=cfg.chat_id)
        runs = db.list_runs(limit=5)

    console.print(
        f"Mapped topics: [bold]{len(topics)}[/bold] | "
        f"[green]completed={counts['completed']}[/green] | "
        f"[red]failed={counts['failed']}[/red] | "
        f"[yellow]uncertain={counts['uncertain']}[/yellow] | "
        f"oversized={counts['skipped_oversized']} | missing={counts['skipped_missing']}"
    )

    if runs:
        rtable = Table(title="Recent Migration Runs")
        rtable.add_column("ID", justify="right")
        rtable.add_column("Mode")
        rtable.add_column("Scope")
        rtable.add_column("Uploaded", justify="right")
        rtable.add_column("Reused", justify="right")
        rtable.add_column("Skipped", justify="right")
        rtable.add_column("Failed", justify="right")
        rtable.add_column("Uncertain", justify="right")
        for r in runs:
            rtable.add_row(
                str(r["id"]),
                "dry-run" if r["dry_run"] else "live",
                r["scope"],
                str(r["assets_uploaded"]),
                str(r["assets_reused"]),
                str(r["assets_skipped"]),
                str(r["assets_failed"]),
                str(r["assets_uncertain"]),
            )
        console.print(rtable)


@main.command()
@click.pass_context
def report(ctx: click.Context) -> None:
    """Show detailed failure, oversized, missing, and uncertain upload report."""
    cfg = load_config(ctx.obj["config_path"])
    with ArchiveDB(ctx.obj["db_path"]) as db:
        issues = [
            u
            for u in db.list_uploads(chat_id=cfg.chat_id)
            if u.state in {"failed", "uncertain", "skipped_oversized", "skipped_missing"}
        ]
        if not issues:
            console.print("[green]No failed, uncertain, oversized, or missing uploads recorded.[/green]")
            return

        table = Table(title="Archive Issues Report")
        table.add_column("Upload ID", justify="right")
        table.add_column("State")
        table.add_column("Attempts", justify="right")
        table.add_column("Thread ID", justify="right")
        table.add_column("Error / Details", overflow="fold")
        for u in issues:
            table.add_row(
                str(u.id),
                u.state,
                str(u.attempt_count),
                str(u.message_thread_id or "-"),
                u.last_error or "-",
            )
        console.print(table)


@main.command("export-manifest")
@click.option(
    "-o",
    "--output",
    "output_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=Path("manifest.json"),
    show_default=True,
    help="Destination JSON path for the exported archive manifest.",
)
@click.pass_context
def export_manifest(ctx: click.Context, output_path: Path) -> None:
    """Export the full SQLite archive state (collections, posts, assets, topics) to JSON."""
    with ArchiveDB(ctx.obj["db_path"]) as db:
        payload = db.export_db_manifest()
    out = output_path.expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    console.print(f"[green]Exported archive manifest to {out}[/green]")


# ---------------------------------------------------------------------------
# bot (live on-demand Instagram-to-Telegram saving)
# ---------------------------------------------------------------------------


@main.command()
@click.option(
    "--cookies",
    "cookies_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Optional Netscape cookies.txt for authorized Instagram downloads.",
)
@click.option(
    "--cookies-from-browser",
    default=None,
    help="Optional browser name (e.g., chrome, firefox, safari) to read Instagram cookies from.",
)
@click.option(
    "--downloads-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=DEFAULT_DATA_DIR / "live-downloads",
    show_default=True,
    help="Persistent folder where live-saved original media files are kept.",
)
@click.option(
    "--poll-timeout",
    type=int,
    default=20,
    show_default=True,
    help="Telegram long-polling timeout in seconds.",
)
@click.option(
    "--allow-user",
    "allow_users",
    multiple=True,
    type=int,
    help="Additional friend Telegram user ID to allowlist (can be repeated; also reads IGARCHIVE_ALLOWED_USER_IDS).",
)
@click.option(
    "--as-document",
    is_flag=True,
    default=False,
    help="Upload photos uncompressed via sendDocument.",
)
@click.option(
    "--compress-oversized",
    is_flag=True,
    default=False,
    help="Compress oversized (>50 MB) videos into a separate FFmpeg derivative.",
)
@click.option(
    "--once",
    is_flag=True,
    default=False,
    help="Poll queued Telegram messages once, archive them, and exit (ideal for Termux:Widget or scheduled runs).",
)
@click.pass_context
def bot(
    ctx: click.Context,
    cookies_file: Path | None,
    cookies_from_browser: str | None,
    downloads_dir: Path,
    poll_timeout: int,
    allow_users: tuple[int, ...],
    as_document: bool,
    compress_oversized: bool,
    once: bool,
) -> None:
    """Run the live Instagram-to-Telegram saving bot (single-user or allowlisted friends, long polling)."""
    cfg = load_config(ctx.obj["config_path"])
    if not cfg.is_configured or cfg.chat_id is None or cfg.owner_user_id is None:
        raise click.ClickException(
            "Bot destination and owner_user_id are not configured. Run `python -m igarchive setup` first."
        )

    token, token_source = SecretStore().load_bot_token()
    if not token:
        raise click.ClickException(
            "Telegram bot token not found in macOS Keychain or environment. Run `python -m igarchive setup`."
        )

    extra_ids: list[int] = list(allow_users)
    env_allowed = os.environ.get("IGARCHIVE_ALLOWED_USER_IDS", "").strip()
    if env_allowed:
        for tok in env_allowed.replace(";", ",").split(","):
            tok = tok.strip()
            if tok:
                try:
                    extra_ids.append(int(tok))
                except ValueError as exc:
                    raise click.ClickException(f"Invalid IGARCHIVE_ALLOWED_USER_IDS entry: '{tok}'") from exc

    downloader = GalleryDLDownloader(
        downloads_root=downloads_dir,
        cookies_file=cookies_file,
        cookies_from_browser=cookies_from_browser,
    )

    with ArchiveDB(ctx.obj["db_path"]) as db:
        # Compute initial allowed sets (ArchiveBot will also register owner & extra_ids + sync allowlists)
        allowed_dest_chats = {int(cfg.chat_id)}
        allowed_replies = {int(cfg.chat_id), int(cfg.owner_user_id), *extra_ids}
        for u in db.list_bot_users(enabled_only=True):
            allowed_replies.add(u.user_id)
            if u.chat_id is not None:
                allowed_dest_chats.add(u.chat_id)
                allowed_replies.add(u.chat_id)

        friend_count = len([u for u in db.list_bot_users(enabled_only=True) if u.role != "owner"])
        console.print(
            Panel(
                f"Bot: [bold]@{cfg.bot_username}[/bold] (token from {token_source})\n"
                f"Owner ID: [bold]{cfg.owner_user_id}[/bold] | Allowlisted friends in DB: [bold]{friend_count}[/bold] (+{len(extra_ids)} CLI/env)\n"
                f"Primary Archive Group: [bold]{cfg.chat_title}[/bold] (chat_id={cfg.chat_id})\n"
                f"Downloads dir: {downloads_dir.expanduser().resolve()}\n"
                f"Cookies: {cookies_file or cookies_from_browser or '<none (public/authorized posts only)>'}\n"
                "Press Ctrl+C for graceful shutdown.",
                title="igarchive Live Bot Running",
                border_style="green",
                expand=False,
            )
        )

        with TelegramClient(
            token,
            api_base_url=cfg.api_base_url,
            allowed_chat_ids=allowed_dest_chats,
            allowed_reply_chat_ids=allowed_replies,
        ) as client:
            runner = ArchiveBot(
                db=db,
                config=cfg,
                client=client,
                downloader=downloader,
                extra_allowed_user_ids=extra_ids,
                derivatives_dir=DEFAULT_DERIVATIVES_DIR,
                as_document=as_document,
                compress_oversized=compress_oversized,
            )
            try:
                if once:
                    runner.run_forever(poll_timeout=2, max_loops=2)
                else:
                    runner.run_forever(poll_timeout=poll_timeout)
            except TelegramAPIError as exc:
                raise click.ClickException(str(exc)) from exc

    console.print("[yellow]igarchive bot stopped cleanly.[/yellow]")


# ---------------------------------------------------------------------------
# friends (multi-user allowlist CLI management)
# ---------------------------------------------------------------------------


@main.group()
def friends() -> None:
    """Manage allowlisted friends for multi-user live bot mode."""


@friends.command("add")
@click.argument("user_id", type=int)
@click.option("--username", default=None, help="Optional Telegram username label.")
@click.pass_context
def friends_add(ctx: click.Context, user_id: int, username: str | None) -> None:
    """Allowlist a friend's Telegram user ID so they can run /bind with their own private group."""
    with ArchiveDB(ctx.obj["db_path"]) as db:
        u = db.upsert_bot_user(user_id, role="friend", username=username, enabled=True)
    console.print(
        f"[green]Allowlisted friend user_id={u.user_id}.[/green] "
        "They can now DM your bot `/bind` to link their own private Telegram forum group."
    )


@friends.command("remove")
@click.argument("user_id", type=int)
@click.pass_context
def friends_remove(ctx: click.Context, user_id: int) -> None:
    """Revoke a friend's access to the live bot."""
    with ArchiveDB(ctx.obj["db_path"]) as db:
        removed = db.disable_bot_user(user_id)
    if removed:
        console.print(f"[green]Revoked access for friend user_id={user_id}.[/green]")
    else:
        console.print(f"[yellow]User {user_id} not found as an active friend (owner cannot be removed).[/yellow]")


@friends.command("list")
@click.pass_context
def friends_list(ctx: click.Context) -> None:
    """List allowlisted bot users and their bound private Telegram groups."""
    with ArchiveDB(ctx.obj["db_path"]) as db:
        users = db.list_bot_users()
    if not users:
        console.print("[yellow]No bot users registered yet.[/yellow]")
        return

    table = Table(title="Allowlisted Bot Users")
    table.add_column("User ID", justify="right")
    table.add_column("Role")
    table.add_column("Username")
    table.add_column("Bound Group")
    table.add_column("Chat ID", justify="right")
    table.add_column("Status")
    for u in users:
        table.add_row(
            str(u.user_id),
            u.role,
            f"@{u.username}" if u.username else "-",
            u.chat_title or "[dim]not bound[/dim]",
            str(u.chat_id) if u.chat_id else "-",
            "[green]enabled[/green]" if u.enabled else "[red]disabled[/red]",
        )
    console.print(table)


if __name__ == "__main__":
    main()
