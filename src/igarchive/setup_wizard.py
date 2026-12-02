"""Interactive Telegram setup wizard (`python -m igarchive setup`)."""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click
from rich.console import Console
from rich.panel import Panel

from igarchive.config import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_TELEGRAM_API_BASE,
    TELEGRAM_LOCAL_SERVER_MAX_BYTES,
    TELEGRAM_MAX_VIDEO_BYTES,
    ArchiveConfig,
    load_config,
    save_config,
)
from igarchive.credentials import ENV_TOKEN_KEY, SecretStore, SecretStoreError, mask_token
from igarchive.telegram import (
    TelegramAPIError,
    TelegramClient,
    TelegramDestinationError,
    TelegramWebhookConflictError,
)


@dataclass(slots=True)
class DiscoveredSetupMessage:
    chat_id: int
    chat_title: str
    sender_user_id: int | None
    update_id: int


def generate_setup_command() -> str:
    return f"/igarchive_setup_{secrets.token_hex(4)}"


def find_setup_message_in_updates(
    updates: list[dict[str, Any]],
    expected_command: str,
) -> DiscoveredSetupMessage | None:
    """Scan Telegram getUpdates results for our unique one-time setup command."""
    target = expected_command.strip().lower()
    for upd in reversed(updates):
        msg = upd.get("message") or upd.get("channel_post")
        if not isinstance(msg, dict):
            continue
        text = str(msg.get("text") or "").strip().lower()
        # Allow `/igarchive_setup_xxxx` or `/igarchive_setup_xxxx@botusername`
        first_tok = text.split()[0] if text else ""
        if first_tok == target or first_tok.startswith(f"{target}@"):
            chat = msg.get("chat") or {}
            sender = msg.get("from") or {}
            if "id" in chat:
                return DiscoveredSetupMessage(
                    chat_id=int(chat["id"]),
                    chat_title=str(chat.get("title") or "(untitled chat)"),
                    sender_user_id=int(sender["id"]) if "id" in sender else None,
                    update_id=int(upd.get("update_id", 0)),
                )
    return None


def run_setup_wizard(
    *,
    console: Console,
    config_path: Path = DEFAULT_CONFIG_PATH,
    api_base_url: str = DEFAULT_TELEGRAM_API_BASE,
    secret_store: SecretStore | None = None,
    poll_timeout_seconds: float = 120.0,
) -> ArchiveConfig:
    """Guide the user through secure bot validation and private forum supergroup binding."""
    store = secret_store or SecretStore()
    existing_cfg = load_config(config_path)

    console.print(
        Panel(
            "This wizard connects your Telegram bot to your [bold]private Telegram supergroup[/bold] "
            "with Forum Topics enabled.\n"
            "Your bot token is read with hidden input, stored in macOS Keychain, and never printed.",
            title="igarchive Setup Wizard",
            expand=False,
        )
    )

    # 1. Request bot token securely
    existing_token, existing_source = store.load_bot_token()
    if existing_token and click.confirm(
        f"Reuse existing bot token from {existing_source} ({mask_token(existing_token)})?",
        default=True,
    ):
        bot_token = existing_token
    else:
        bot_token = click.prompt("Telegram Bot Token (from @BotFather)", hide_input=True).strip()
        if not bot_token:
            raise click.ClickException("Bot token cannot be empty.")

    # 2. Validate token with getMe
    with TelegramClient(bot_token, api_base_url=api_base_url) as client:
        try:
            me = client.get_me()
        except TelegramAPIError as exc:
            raise click.ClickException(f"getMe validation failed: {exc}") from exc

        bot_id = int(me["id"])
        bot_username = str(me.get("username") or "unknown_bot")
        console.print(f"[green]Verified bot:[/green] @{bot_username} (id={bot_id})")

        # Persist token securely right after getMe passes
        try:
            saved_to = store.save_bot_token(bot_token)
            console.print(f"[green]Stored bot token securely in {saved_to}.[/green]")
        except SecretStoreError as exc:
            console.print(f"[yellow]{exc}[/yellow]")
            console.print(
                f"Continuing with in-memory token for setup; set `{ENV_TOKEN_KEY}` in `.env` before migrating."
            )

        # 3 & 4. Guide user to configure private supergroup & send unique setup command
        setup_cmd = generate_setup_command()
        console.print(
            Panel(
                "1. Create a [bold]private[/bold] Telegram group (do NOT set a public @username).\n"
                "2. Open [bold]Group Info → Edit → Topics[/bold] and turn [bold]Topics ON[/bold].\n"
                f"3. Add [bold]@{bot_username}[/bold] to the group and promote it to [bold]Administrator[/bold] "
                "with [bold]Manage Topics[/bold] (and post/delete messages) enabled.\n"
                f"4. Send this exact one-time command inside that group:\n\n"
                f"   [bold cyan]{setup_cmd}[/bold cyan]\n",
                title="Connect Your Private Archive Group",
                expand=False,
            )
        )

        click.prompt(
            "Press Enter after sending that command in your private group",
            default="",
            show_default=False,
        )

        # 5 & 6. Discover chat_id via getUpdates (never silently delete webhooks on 409!)
        console.print("Polling Telegram `getUpdates` for your setup command…")
        deadline = time.monotonic() + poll_timeout_seconds
        discovered: DiscoveredSetupMessage | None = None
        offset: int | None = None

        while time.monotonic() < deadline:
            try:
                updates = client.get_updates(offset=offset, timeout=5)
            except TelegramWebhookConflictError as exc:
                raise click.ClickException(str(exc)) from exc
            except TelegramAPIError as exc:
                raise click.ClickException(f"getUpdates failed: {exc}") from exc

            if updates:
                offset = max(int(u.get("update_id", 0)) for u in updates) + 1
                discovered = find_setup_message_in_updates(updates, setup_cmd)
                if discovered is not None:
                    break
            time.sleep(1.0)

        if discovered is None:
            raise click.ClickException(
                f"Did not receive `{setup_cmd}` within {int(poll_timeout_seconds)}s. "
                "Ensure the bot is in the group and has Group Privacy disabled (or is an Administrator), then re-run setup."
            )

        # 7, 8 & 11. Verify private supergroup, is_forum=True, no public username, admin + can_manage_topics
        try:
            verified = client.verify_private_forum_destination(discovered.chat_id, bot_id=bot_id)
        except (TelegramDestinationError, TelegramAPIError) as exc:
            raise click.ClickException(f"Destination group verification failed: {exc}") from exc

        chat = verified["chat"]
        chat_title = str(chat.get("title") or discovered.chat_title)
        chat_id = int(chat["id"])

    # 9 & 10. Display destination group & require explicit confirmation before binding
    console.print(
        Panel(
            f"Destination Group: [bold]{chat_title}[/bold]\n"
            f"Chat ID: [bold]{chat_id}[/bold]\n"
            f"Type: supergroup (private, Forum Topics enabled)\n"
            f"Bot Admin: @{bot_username} (can_manage_topics=true)\n"
            f"API Base URL: {api_base_url}",
            title="Confirm Private Archive Destination",
            border_style="green",
            expand=False,
        )
    )
    if not click.confirm("Bind igarchive to this private Telegram supergroup?", default=False):
        raise click.ClickException("Setup cancelled before binding destination.")

    is_local = not api_base_url.rstrip("/").startswith("https://api.telegram.org")
    new_cfg = ArchiveConfig(
        chat_id=chat_id,
        chat_title=chat_title,
        bot_id=bot_id,
        bot_username=bot_username,
        owner_user_id=discovered.sender_user_id or existing_cfg.owner_user_id,
        api_base_url=api_base_url,
        max_video_bytes=TELEGRAM_LOCAL_SERVER_MAX_BYTES if is_local else TELEGRAM_MAX_VIDEO_BYTES,
        source_dir=existing_cfg.source_dir,
    )
    saved_path = save_config(new_cfg, config_path)
    console.print(f"[green]Configuration saved to {saved_path}.[/green]")
    return new_cfg
