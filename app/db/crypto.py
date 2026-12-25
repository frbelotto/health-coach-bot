"""Fernet field encryption and SHA-256 token hashing helpers for SQLite."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

_FERNET_PREFIX = "fernet:"

_ENCRYPTED_COLUMN_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("users", "telegram_user_id", ("username", "display_name", "coach_custom_prompt")),
    ("invite_tokens", "token_hash", ("label",)),
    (
        "user_profile",
        "telegram_user_id",
        (
            "goal",
            "dietary_preferences",
            "restrictions",
            "notes",
            "routine_and_training",
            "active_plan",
        ),
    ),
    ("coach_messages", "telegram_user_id", ("messages_json",)),
    ("meal_drafts", "id", ("draft_json", "message_history_json")),
    ("logged_entries", "id", ("summary_text", "resource_names_json", "coach_tip")),
    ("oauth_tokens", "telegram_user_id", ("access_token", "refresh_token")),
    ("user_llm_config", "telegram_user_id", ("api_key_encrypted",)),
    ("pending_announcements", "id", ("message_text",)),
)


def hash_invite_token(raw_token: str) -> str:
    """Return the SHA-256 hex digest of an invite token for safe storage."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def hash_oauth_state(raw_state: str) -> str:
    """Return the SHA-256 hex digest of an OAuth CSRF state token.

    Intent:
        Ensure ephemeral OAuth state tokens are never persisted in plaintext
        inside SQLite while preserving deterministic single-use lookup.

    Constraints:
        - Output is always a lowercase 64-character hexadecimal SHA-256 digest.
    """
    return hashlib.sha256(raw_state.encode("utf-8")).hexdigest()


class FernetCryptoMixin:
    """Shared Fernet field-encryption helpers attached to DatabaseBase."""

    _fernet: Fernet

    def _init_fernet(self, encryption_key: str) -> None:
        cleaned_key = encryption_key.strip()
        if not cleaned_key:
            raise ValueError("TOKEN_ENCRYPTION_KEY is required and must be a valid Fernet key.")
        try:
            self._fernet = Fernet(cleaned_key.encode("utf-8"))
        except (ValueError, TypeError) as exc:
            raise ValueError(
                "TOKEN_ENCRYPTION_KEY is invalid; generate one with Fernet.generate_key()."
            ) from exc

    def _encrypt(self, value: str) -> str:
        """Encrypt a non-empty string with Fernet using the ``fernet:`` prefix.

        Constraints:
            - Empty strings are returned unchanged.
            - Non-empty values always return a ``fernet:``-prefixed ciphertext.
        """
        if not value:
            return value
        token = self._fernet.encrypt(value.encode("utf-8")).decode("utf-8")
        return f"{_FERNET_PREFIX}{token}"

    def _decrypt(self, value: str) -> str:
        """Decrypt a ``fernet:``-prefixed ciphertext or fail closed on plaintext.

        Constraints:
            - Raises ``RuntimeError`` on ``InvalidToken`` or missing ``fernet:`` prefix
              without leaking ciphertext or plaintext values.
            - Empty strings are returned unchanged.
        """
        if not value:
            return value
        if not value.startswith(_FERNET_PREFIX):
            raise RuntimeError("Database field is missing expected encryption prefix.")
        raw = value.removeprefix(_FERNET_PREFIX).encode("utf-8")
        try:
            return self._fernet.decrypt(raw).decode("utf-8")
        except InvalidToken as exc:
            raise RuntimeError(
                "Failed to decrypt database field with TOKEN_ENCRYPTION_KEY."
            ) from exc

    def _encrypt_optional(self, value: str | None) -> str | None:
        """Encrypt an optional string while preserving SQL ``NULL`` values."""
        if value is None:
            return None
        return self._encrypt(value)

    def _decrypt_optional(self, value: Any) -> str | None:
        """Decrypt an optional database column while preserving ``None``."""
        if value is None:
            return None
        return self._decrypt(str(value))

    def _decrypt_json_list(self, raw: Any) -> list[str]:
        """Decrypt and parse a JSON-encoded list of strings from SQLite.

        Constraints:
            - Returns ``[]`` when ``raw`` is ``None`` or empty.
        """
        text = self._decrypt(str(raw)) if raw else "[]"
        return list(json.loads(text or "[]"))
