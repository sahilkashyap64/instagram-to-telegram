"""Secure secret management (macOS Keychain with documented local .env fallback)."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Protocol

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

from igarchive.config import KEYCHAIN_ACCOUNT, KEYCHAIN_SERVICE

ENV_TOKEN_KEY = "IGARCHIVE_BOT_TOKEN"
_BOT_TOKEN_RE = re.compile(r"(bot)?\d{6,15}:[A-Za-z0-9_-]{20,}")


def redact_secret(text: str | None) -> str:
    """Redact any Telegram bot token occurrences from strings/logs/errors."""
    if not text:
        return ""
    return _BOT_TOKEN_RE.sub(lambda m: f"{m.group(1) or ''}<REDACTED_BOT_TOKEN>", text)


def mask_token(token: str | None) -> str:
    if not token:
        return "<unset>"
    if len(token) <= 10:
        return "****"
    return f"{token[:6]}…{token[-4:]}"


class KeyringBackendProtocol(Protocol):
    def get_password(self, service_name: str, username: str) -> str | None: ...
    def set_password(self, service_name: str, username: str, password: str) -> None: ...
    def delete_password(self, service_name: str, username: str) -> None: ...


class SecretStoreError(RuntimeError):
    """Raised when secure credential storage fails."""


def _read_dotenv_token(env_file: Path) -> str | None:
    if not env_file.exists() or not env_file.is_file():
        return None
    try:
        for raw_line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() == ENV_TOKEN_KEY:
                cleaned = value.strip().strip('"').strip("'").strip()
                if cleaned:
                    return cleaned
    except OSError:
        return None
    return None


class SecretStore:
    """Stores Telegram bot token in macOS Keychain with env-var / local .env fallback."""

    def __init__(
        self,
        service_name: str = KEYCHAIN_SERVICE,
        account_name: str = KEYCHAIN_ACCOUNT,
        backend: KeyringBackendProtocol | None = None,
        dotenv_path: Path | None = None,
    ) -> None:
        self.service_name = service_name
        self.account_name = account_name
        self._backend = backend or keyring
        self.dotenv_path = dotenv_path or (Path.cwd() / ".env")

    def load_bot_token(self) -> tuple[str | None, str]:
        """Return (token, source) where source is 'env', 'keychain', 'dotenv', or 'none'."""
        env_val = os.environ.get(ENV_TOKEN_KEY, "").strip()
        if env_val:
            return env_val, "env"

        try:
            kc_val = self._backend.get_password(self.service_name, self.account_name)
            if kc_val and kc_val.strip():
                return kc_val.strip(), "keychain"
        except KeyringError:
            pass

        dotenv_val = _read_dotenv_token(self.dotenv_path)
        if dotenv_val:
            return dotenv_val, "dotenv"

        return None, "none"

    def save_bot_token(self, token: str) -> str:
        """Persist bot token in macOS Keychain; raises SecretStoreError if Keychain is unavailable."""
        cleaned = token.strip()
        if not cleaned:
            raise SecretStoreError("Bot token cannot be empty.")
        try:
            self._backend.set_password(self.service_name, self.account_name, cleaned)
            return "keychain"
        except KeyringError as exc:
            raise SecretStoreError(
                f"Could not save token to macOS Keychain ({exc}). "
                f"Fallback: place `{ENV_TOKEN_KEY}=...` in a git-ignored `.env` file (chmod 600)."
            ) from exc

    def clear_bot_token(self) -> bool:
        try:
            self._backend.delete_password(self.service_name, self.account_name)
            return True
        except PasswordDeleteError:
            return False
        except KeyringError as exc:
            raise SecretStoreError(f"Failed to delete token from macOS Keychain: {exc}") from exc
