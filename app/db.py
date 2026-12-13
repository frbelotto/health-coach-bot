from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite
from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr

from app.ai.providers import AllowedProvider, UserLLMConfig

logger = logging.getLogger(__name__)
INVITE_TOKEN_PURGE_DAYS = 30
_SQLITE_DELETE_CHUNK_SIZE = 500
_FERNET_PREFIX = "fernet:"
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_ENCRYPTED_COLUMN_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("users", "telegram_user_id", ("username", "display_name")),
    ("invite_tokens", "token_hash", ("label",)),
    ("user_profile", "telegram_user_id", ("goal", "dietary_preferences", "restrictions", "notes")),
    ("coach_messages", "telegram_user_id", ("messages_json",)),
    ("meal_drafts", "id", ("draft_json", "message_history_json", "media_paths_json")),
    ("logged_entries", "id", ("summary_text", "resource_names_json")),
    ("oauth_tokens", "telegram_user_id", ("access_token", "refresh_token")),
    ("user_llm_config", "telegram_user_id", ("api_key_encrypted",)),
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _restrict_path_permissions(path: Path, mode: int) -> None:
    """Restrict filesystem permissions on POSIX hosts; no-op elsewhere."""
    if os.name != "posix" or not path.exists():
        return
    try:
        os.chmod(path, mode)
    except OSError as exc:
        logger.warning("Could not set permissions %o on %s: %s", mode, path, exc)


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


@dataclass(slots=True)
class UserRecord:
    telegram_user_id: int
    role: str
    username: str | None
    display_name: str | None
    language_code: str | None
    language_name: str | None
    iana_timezone: str | None
    weekly_summary_enabled: bool
    weekly_summary_day_of_week: int | None
    weekly_summary_hour: int | None
    weekly_summary_minute: int | None
    last_weekly_summary_key: str | None
    privacy_accepted_at: datetime | None
    created_at: datetime
    updated_at: datetime


@dataclass(slots=True)
class InviteTokenRecord:
    token_hash: str
    created_by: int
    label: str
    expires_at: datetime
    used_by: int | None
    used_at: datetime | None
    created_at: datetime


@dataclass(slots=True)
class OAuthTokenRecord:
    telegram_user_id: int
    access_token: str
    refresh_token: str
    expires_at: datetime
    refresh_issued_at: datetime
    scope: str
    expiry_alert_sent: bool


@dataclass(slots=True)
class MealDraftRecord:
    id: int
    telegram_user_id: int
    chat_id: int
    preview_message_id: int | None
    status: str
    granularity_mode: str
    draft_json: str
    message_history_json: str | None
    media_paths: list[str]
    created_at: datetime
    updated_at: datetime
    expires_at: datetime


@dataclass(slots=True)
class LoggedEntryRecord:
    id: int
    draft_id: int | None
    telegram_user_id: int
    data_type: str
    resource_names: list[str]
    summary_text: str
    created_at: datetime


@dataclass(slots=True)
class UserProfileRecord:
    telegram_user_id: int
    goal: str
    dietary_preferences: str
    restrictions: str
    notes: str
    updated_at: datetime


@dataclass(slots=True)
class CleanupStats:
    """Summary of rows and legacy media paths purged by periodic maintenance."""

    stale_media_paths: list[str]
    deleted_drafts: int
    deleted_logged_entries: int
    deleted_invite_tokens: int
    deleted_oauth_states: int


class Database:
    """Asynchronous SQLite persistence layer."""

    def __init__(self, db_path: Path, encryption_key: str) -> None:
        self.db_path = db_path
        cleaned_key = encryption_key.strip()
        if not cleaned_key:
            raise ValueError("TOKEN_ENCRYPTION_KEY is required and must be a valid Fernet key.")
        try:
            self._fernet: Fernet = Fernet(cleaned_key.encode("utf-8"))
        except (ValueError, TypeError) as exc:
            raise ValueError(
                "TOKEN_ENCRYPTION_KEY is invalid; generate one with Fernet.generate_key()."
            ) from exc
        self._invite_lock = asyncio.Lock()

    def _encrypt(self, value: str) -> str:
        """Encrypt a non-empty string with Fernet using the ``fernet:`` prefix.

        Intent:
            Protect sensitive database fields at rest while tagging ciphertexts
            so migrations and readers can distinguish encrypted values.

        Constraints:
            - Empty strings are returned unchanged.
            - Non-empty values always return a ``fernet:``-prefixed ciphertext.
        """
        if not value:
            return value
        token = self._fernet.encrypt(value.encode("utf-8")).decode("utf-8")
        return f"{_FERNET_PREFIX}{token}"

    def _decrypt(self, value: str) -> str:
        """Decrypt a ``fernet:``-prefixed ciphertext or return empty/legacy text.

        Intent:
            Transparently decode encrypted database columns while failing
            explicitly if ``TOKEN_ENCRYPTION_KEY`` does not match.

        Constraints:
            - Raises ``RuntimeError`` on ``InvalidToken`` without leaking ciphertext.
            - Empty strings are returned unchanged.
        """
        if not value:
            return value
        if value.startswith(_FERNET_PREFIX):
            raw = value.removeprefix(_FERNET_PREFIX).encode("utf-8")
            try:
                return self._fernet.decrypt(raw).decode("utf-8")
            except InvalidToken as exc:
                raise RuntimeError(
                    "Failed to decrypt database field with TOKEN_ENCRYPTION_KEY."
                ) from exc
        return value

    def _encrypt_optional(self, value: str | None) -> str | None:
        """Encrypt an optional string while preserving SQL ``NULL`` values.

        Intent:
            Allow nullable identity and history columns to keep ``NULL`` semantics
            (e.g., for ``COALESCE`` updates) without storing plaintext strings.
        """
        if value is None:
            return None
        return self._encrypt(value)

    def _decrypt_optional(self, value: Any) -> str | None:
        """Decrypt an optional database column while preserving ``None``.

        Intent:
            Normalize nullable SQLite values during row-to-record hydration.
        """
        if value is None:
            return None
        return self._decrypt(str(value))

    def _decrypt_json_list(self, raw: Any) -> list[str]:
        """Decrypt and parse a JSON-encoded list of strings from SQLite.

        Intent:
            Centralize decryption and JSON decoding for ``media_paths_json``
            and ``resource_names_json`` across reads, cleanup, and offboarding.

        Constraints:
            - Returns ``[]`` when ``raw`` is ``None`` or empty.
        """
        text = self._decrypt(str(raw)) if raw else "[]"
        return list(json.loads(text or "[]"))

    def _restrict_db_files(self) -> None:
        _restrict_path_permissions(self.db_path.parent, 0o700)
        for suffix in ("", "-wal", "-shm"):
            _restrict_path_permissions(Path(f"{self.db_path}{suffix}"), 0o600)

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        _restrict_path_permissions(self.db_path.parent, 0o700)
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA journal_mode=WAL;")
            await conn.execute("PRAGMA foreign_keys=ON;")
            await conn.execute("PRAGMA secure_delete = ON;")
            self._restrict_db_files()
            yield conn

    async def init(self) -> None:
        async with self._connect() as conn:
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    telegram_user_id INTEGER PRIMARY KEY,
                    role TEXT NOT NULL CHECK (role IN ('admin', 'member')),
                    username TEXT,
                    display_name TEXT,
                    language_code TEXT,
                    language_name TEXT,
                    iana_timezone TEXT,
                    weekly_summary_enabled INTEGER NOT NULL DEFAULT 0,
                    weekly_summary_day_of_week INTEGER CHECK (weekly_summary_day_of_week BETWEEN 0 AND 6),
                    weekly_summary_hour INTEGER CHECK (weekly_summary_hour BETWEEN 0 AND 23),
                    weekly_summary_minute INTEGER CHECK (weekly_summary_minute BETWEEN 0 AND 59),
                    last_weekly_summary_key TEXT,
                    privacy_accepted_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS invite_tokens (
                    token_hash TEXT PRIMARY KEY,
                    created_by INTEGER NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    expires_at TEXT NOT NULL,
                    used_by INTEGER,
                    used_at TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (created_by) REFERENCES users(telegram_user_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS user_llm_config (
                    telegram_user_id INTEGER PRIMARY KEY,
                    provider TEXT NOT NULL,
                    api_key_encrypted TEXT NOT NULL,
                    default_model TEXT NOT NULL,
                    fast_model TEXT NOT NULL,
                    coach_model TEXT NOT NULL,
                    fallback_models_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (telegram_user_id) REFERENCES users(telegram_user_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS oauth_tokens (
                    telegram_user_id INTEGER PRIMARY KEY,
                    access_token TEXT NOT NULL,
                    refresh_token TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    refresh_issued_at TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    expiry_alert_sent INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (telegram_user_id) REFERENCES users(telegram_user_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS oauth_states (
                    state TEXT PRIMARY KEY,
                    telegram_user_id INTEGER NOT NULL,
                    expires_at TEXT NOT NULL,
                    FOREIGN KEY (telegram_user_id) REFERENCES users(telegram_user_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS meal_drafts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_user_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    preview_message_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'active',
                    granularity_mode TEXT NOT NULL DEFAULT 'separated',
                    draft_json TEXT NOT NULL,
                    message_history_json TEXT,
                    media_paths_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    FOREIGN KEY (telegram_user_id) REFERENCES users(telegram_user_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_meal_drafts_user_status
                    ON meal_drafts (telegram_user_id, status, updated_at DESC);

                CREATE TABLE IF NOT EXISTS logged_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    draft_id INTEGER,
                    telegram_user_id INTEGER NOT NULL,
                    data_type TEXT NOT NULL,
                    resource_names_json TEXT NOT NULL,
                    summary_text TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (draft_id) REFERENCES meal_drafts(id) ON DELETE SET NULL,
                    FOREIGN KEY (telegram_user_id) REFERENCES users(telegram_user_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS user_profile (
                    telegram_user_id INTEGER PRIMARY KEY,
                    goal TEXT NOT NULL DEFAULT '',
                    dietary_preferences TEXT NOT NULL DEFAULT '',
                    restrictions TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (telegram_user_id) REFERENCES users(telegram_user_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS coach_messages (
                    telegram_user_id INTEGER PRIMARY KEY,
                    messages_json TEXT NOT NULL DEFAULT '[]',
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (telegram_user_id) REFERENCES users(telegram_user_id) ON DELETE CASCADE
                );
                """
            )
            await conn.commit()
            await self._verify_existing_ciphertext_key(conn)
            migrated_counts, purged_states = await self._migrate_plaintext_fields_in_conn(conn)
            await conn.commit()
            if migrated_counts or purged_states > 0:
                await conn.execute("VACUUM;")
                await conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                logger.info(
                    "Completed startup SQLite encryption migration (tables=%s, purged_legacy_oauth_states=%d)",
                    migrated_counts,
                    purged_states,
                )
        self._restrict_db_files()

    async def _verify_existing_ciphertext_key(self, conn: aiosqlite.Connection) -> None:
        """Verify ``TOKEN_ENCRYPTION_KEY`` against existing ``fernet:`` samples before migrating.

        Intent:
            Fail fast on startup if the configured key does not match previously
            encrypted rows, preventing mixed-key database corruption during migration.

        Constraints:
            - Must not mutate any rows.
            - Raises ``RuntimeError`` if any existing ``fernet:`` sample fails decryption.
        """
        for table, _pk_col, columns in _ENCRYPTED_COLUMN_SPECS:
            for col in columns:
                cur = await conn.execute(
                    f"SELECT {col} FROM {table} WHERE substr({col}, 1, 7) = ? LIMIT 1",
                    (_FERNET_PREFIX,),
                )
                row = await cur.fetchone()
                if row is not None:
                    self._decrypt(str(row[col]))

    async def _migrate_plaintext_fields_in_conn(
        self,
        conn: aiosqlite.Connection,
    ) -> tuple[dict[str, int], int]:
        """Idempotently encrypt legacy plaintext columns and purge non-hashed OAuth states.

        Intent:
            Upgrade pre-existing plaintext databases in place inside a single
            transaction while acting as a fast no-op on already-migrated databases.

        Constraints:
            - Preserves ``NULL``, empty strings, and existing ``fernet:`` ciphertexts.
            - Never logs user IDs or field values; returns aggregate counts only.
        """
        migrated_counts: dict[str, int] = {}
        for table, pk_col, columns in _ENCRYPTED_COLUMN_SPECS:
            where_clause = " OR ".join(
                f"({col} IS NOT NULL AND {col} != '' AND substr({col}, 1, 7) != ?)"
                for col in columns
            )
            cur = await conn.execute(
                f"SELECT {pk_col}, {', '.join(columns)} FROM {table} WHERE {where_clause}",
                (_FERNET_PREFIX,) * len(columns),
            )
            rows = await cur.fetchall()
            if not rows:
                continue

            set_clause = ", ".join(f"{col} = ?" for col in columns)
            updates: list[tuple[Any, ...]] = []
            for row in rows:
                encrypted_values: list[Any] = []
                for col in columns:
                    val = row[col]
                    if val is None or val == "" or str(val).startswith(_FERNET_PREFIX):
                        encrypted_values.append(val)
                    else:
                        encrypted_values.append(self._encrypt(str(val)))
                encrypted_values.append(row[pk_col])
                updates.append(tuple(encrypted_values))

            await conn.executemany(
                f"UPDATE {table} SET {set_clause} WHERE {pk_col} = ?",
                updates,
            )
            migrated_counts[table] = len(updates)

        state_cur = await conn.execute("SELECT state FROM oauth_states")
        legacy_states = [
            str(row["state"])
            for row in await state_cur.fetchall()
            if not _SHA256_HEX_RE.fullmatch(str(row["state"]))
        ]
        purged_states = 0
        for start in range(0, len(legacy_states), _SQLITE_DELETE_CHUNK_SIZE):
            chunk = legacy_states[start : start + _SQLITE_DELETE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            del_cur = await conn.execute(
                f"DELETE FROM oauth_states WHERE state IN ({placeholders})",
                chunk,
            )
            purged_states += del_cur.rowcount

        return migrated_counts, purged_states

    # ------------------------------------------------------------------
    # Users & Invites (Multi-tenant access control)
    # ------------------------------------------------------------------
    def _row_to_user(self, row: aiosqlite.Row) -> UserRecord:
        return UserRecord(
            telegram_user_id=int(row["telegram_user_id"]),
            role=str(row["role"]),
            username=self._decrypt_optional(row["username"]),
            display_name=self._decrypt_optional(row["display_name"]),
            language_code=str(row["language_code"]) if row["language_code"] is not None else None,
            language_name=str(row["language_name"]) if row["language_name"] is not None else None,
            iana_timezone=str(row["iana_timezone"]) if row["iana_timezone"] is not None else None,
            weekly_summary_enabled=bool(row["weekly_summary_enabled"]),
            weekly_summary_day_of_week=(
                int(row["weekly_summary_day_of_week"])
                if row["weekly_summary_day_of_week"] is not None
                else None
            ),
            weekly_summary_hour=(
                int(row["weekly_summary_hour"]) if row["weekly_summary_hour"] is not None else None
            ),
            weekly_summary_minute=(
                int(row["weekly_summary_minute"])
                if row["weekly_summary_minute"] is not None
                else None
            ),
            last_weekly_summary_key=(
                str(row["last_weekly_summary_key"])
                if row["last_weekly_summary_key"] is not None
                else None
            ),
            privacy_accepted_at=_parse_iso(
                str(row["privacy_accepted_at"]) if row["privacy_accepted_at"] else None
            ),
            created_at=_parse_iso(str(row["created_at"])) or _utc_now(),
            updated_at=_parse_iso(str(row["updated_at"])) or _utc_now(),
        )

    def _row_to_invite(self, row: aiosqlite.Row) -> InviteTokenRecord:
        return InviteTokenRecord(
            token_hash=str(row["token_hash"]),
            created_by=int(row["created_by"]),
            label=self._decrypt(str(row["label"] or "")),
            expires_at=_parse_iso(str(row["expires_at"])) or _utc_now(),
            used_by=int(row["used_by"]) if row["used_by"] is not None else None,
            used_at=_parse_iso(str(row["used_at"]) if row["used_at"] else None),
            created_at=_parse_iso(str(row["created_at"])) or _utc_now(),
        )

    async def ensure_admin_user(
        self,
        telegram_user_id: int,
        *,
        username: str | None = None,
        display_name: str | None = None,
    ) -> UserRecord:
        """Idempotently bootstrap or promote the configured administrator account."""
        now = _iso(_utc_now())
        enc_username = self._encrypt_optional(username)
        enc_display_name = self._encrypt_optional(display_name)
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO users (
                    telegram_user_id, role, username, display_name, created_at, updated_at
                ) VALUES (?, 'admin', ?, ?, ?, ?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET
                    role = 'admin',
                    username = COALESCE(excluded.username, users.username),
                    display_name = COALESCE(excluded.display_name, users.display_name),
                    updated_at = excluded.updated_at
                """,
                (telegram_user_id, enc_username, enc_display_name, now, now),
            )
            await conn.commit()
        user = await self.get_user(telegram_user_id)
        assert user is not None
        return user

    async def get_user(self, telegram_user_id: int) -> UserRecord | None:
        """Fetch an active user by Telegram ID, or None if unauthorized."""
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            return self._row_to_user(row) if row else None

    async def is_active_user(self, telegram_user_id: int) -> bool:
        """Return True when telegram_user_id belongs to an authorized user."""
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT 1 FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            return await cur.fetchone() is not None

    async def list_users(self) -> list[UserRecord]:
        """List all authorized users ordered with admin first, then by creation time."""
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM users
                ORDER BY CASE WHEN role = 'admin' THEN 0 ELSE 1 END, created_at ASC
                """
            )
            rows = await cur.fetchall()
            return [self._row_to_user(row) for row in rows]

    async def count_users(self) -> int:
        """Return the total number of active users."""
        async with self._connect() as conn:
            cur = await conn.execute("SELECT COUNT(*) AS cnt FROM users")
            row = await cur.fetchone()
            return int(row["cnt"]) if row else 0

    async def count_pending_invites(self) -> int:
        """Return the count of unused, unexpired invite tokens."""
        now = _iso(_utc_now())
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT COUNT(*) AS cnt FROM invite_tokens WHERE used_by IS NULL AND expires_at > ?",
                (now,),
            )
            row = await cur.fetchone()
            return int(row["cnt"]) if row else 0

    async def touch_user_identity(
        self,
        telegram_user_id: int,
        *,
        username: str | None = None,
        display_name: str | None = None,
    ) -> None:
        """Refresh stored Telegram username/display_name if changed."""
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT username, display_name FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            if not row:
                return
            if (
                self._decrypt_optional(row["username"]) == username
                and self._decrypt_optional(row["display_name"]) == display_name
            ):
                return
            await conn.execute(
                """
                UPDATE users
                SET username = ?, display_name = ?, updated_at = ?
                WHERE telegram_user_id = ?
                """,
                (
                    self._encrypt_optional(username),
                    self._encrypt_optional(display_name),
                    _iso(_utc_now()),
                    telegram_user_id,
                ),
            )
            await conn.commit()

    async def create_invite_token(
        self,
        *,
        created_by: int,
        label: str = "",
        ttl_days: int = 7,
    ) -> tuple[str, InviteTokenRecord]:
        """Generate a single-use invite token, persisting only its SHA-256 hash."""
        raw_token = secrets.token_urlsafe(24)
        token_hash = hash_invite_token(raw_token)
        now = _utc_now()
        expires_at = now + timedelta(days=max(ttl_days, 1))
        clean_label = label.strip()[:64]

        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO invite_tokens (
                    token_hash, created_by, label, expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (token_hash, created_by, self._encrypt(clean_label), _iso(expires_at), _iso(now)),
            )
            cur = await conn.execute(
                "SELECT * FROM invite_tokens WHERE token_hash = ?",
                (token_hash,),
            )
            row = await cur.fetchone()
            await conn.commit()
        assert row is not None
        return raw_token, self._row_to_invite(row)

    async def redeem_invite_token(
        self,
        raw_token: str,
        *,
        telegram_user_id: int,
        username: str | None = None,
        display_name: str | None = None,
        max_users: int = 100,
    ) -> tuple[str, InviteTokenRecord | None]:
        """Atomically redeem an invite token and register the new member, enforcing max_users."""
        if not raw_token.strip():
            return "invalid", None

        token_hash = hash_invite_token(raw_token.strip())
        now_dt = _utc_now()
        now = _iso(now_dt)

        async with self._invite_lock, self._connect() as conn:
            # Existing active members do not consume an invite token
            existing_cur = await conn.execute(
                "SELECT 1 FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            if await existing_cur.fetchone() is not None:
                return "already_member", None

            inv_cur = await conn.execute(
                "SELECT * FROM invite_tokens WHERE token_hash = ?",
                (token_hash,),
            )
            inv_row = await inv_cur.fetchone()
            if not inv_row:
                return "invalid", None

            invite = self._row_to_invite(inv_row)
            if invite.used_by is not None:
                return "used", invite
            if invite.expires_at <= now_dt:
                return "expired", invite

            cnt_cur = await conn.execute("SELECT COUNT(*) AS cnt FROM users")
            cnt_row = await cnt_cur.fetchone()
            active_count = int(cnt_row["cnt"]) if cnt_row else 0
            if active_count >= max_users:
                return "limit_reached", invite

            upd_cur = await conn.execute(
                """
                UPDATE invite_tokens
                SET used_by = ?, used_at = ?
                WHERE token_hash = ? AND used_by IS NULL AND expires_at > ?
                """,
                (telegram_user_id, now, token_hash, now),
            )
            if upd_cur.rowcount != 1:
                return "used", invite

            await conn.execute(
                """
                INSERT INTO users (
                    telegram_user_id, role, username, display_name, created_at, updated_at
                ) VALUES (?, 'member', ?, ?, ?, ?)
                """,
                (
                    telegram_user_id,
                    self._encrypt_optional(username),
                    self._encrypt_optional(display_name),
                    now,
                    now,
                ),
            )
            final_cur = await conn.execute(
                "SELECT * FROM invite_tokens WHERE token_hash = ?",
                (token_hash,),
            )
            final_row = await final_cur.fetchone()
            await conn.commit()

        assert final_row is not None
        return "ok", self._row_to_invite(final_row)

    async def delete_user_completely(self, telegram_user_id: int) -> tuple[bool, list[str]]:
        """Delete a user and cascade-purge all user-owned SQLite rows, returning media paths."""
        async with self._connect() as conn:
            cur_media = await conn.execute(
                "SELECT media_paths_json FROM meal_drafts WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            media_rows = await cur_media.fetchall()
            paths: list[str] = []
            for row in media_rows:
                paths.extend(self._decrypt_json_list(row["media_paths_json"]))

            del_cur = await conn.execute(
                "DELETE FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            await conn.commit()
            return del_cur.rowcount > 0, paths

    async def reset_user_personal_data(self, telegram_user_id: int) -> list[str]:
        """Purge personal data for an account (used by Admin /delete_data) while preserving role."""
        now = _iso(_utc_now())
        async with self._connect() as conn:
            cur_media = await conn.execute(
                "SELECT media_paths_json FROM meal_drafts WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            media_rows = await cur_media.fetchall()
            paths: list[str] = []
            for row in media_rows:
                paths.extend(self._decrypt_json_list(row["media_paths_json"]))

            for table in (
                "logged_entries",
                "meal_drafts",
                "user_profile",
                "coach_messages",
                "user_llm_config",
                "oauth_tokens",
                "oauth_states",
            ):
                await conn.execute(
                    f"DELETE FROM {table} WHERE telegram_user_id = ?",
                    (telegram_user_id,),
                )

            await conn.execute(
                """
                UPDATE users
                SET language_code = NULL,
                    language_name = NULL,
                    iana_timezone = NULL,
                    weekly_summary_enabled = 0,
                    weekly_summary_day_of_week = NULL,
                    weekly_summary_hour = NULL,
                    weekly_summary_minute = NULL,
                    last_weekly_summary_key = NULL,
                    privacy_accepted_at = NULL,
                    updated_at = ?
                WHERE telegram_user_id = ?
                """,
                (now, telegram_user_id),
            )
            await conn.commit()
        return paths

    async def update_user_locale(
        self,
        telegram_user_id: int,
        *,
        language_code: str,
        language_name: str,
        iana_timezone: str,
    ) -> UserRecord:
        """Persist a user's preferred language and validated IANA timezone."""
        ZoneInfo(iana_timezone)
        now = _iso(_utc_now())
        async with self._connect() as conn:
            await conn.execute(
                """
                UPDATE users
                SET language_code = ?,
                    language_name = ?,
                    iana_timezone = ?,
                    updated_at = ?
                WHERE telegram_user_id = ?
                """,
                (
                    language_code.strip(),
                    language_name.strip(),
                    iana_timezone.strip(),
                    now,
                    telegram_user_id,
                ),
            )
            await conn.commit()
        user = await self.get_user(telegram_user_id)
        assert user is not None
        return user

    async def mark_weekly_summary_sent(self, telegram_user_id: int, week_key: str) -> None:
        """Record the ISO week key after successful weekly summary delivery."""
        now = _iso(_utc_now())
        async with self._connect() as conn:
            await conn.execute(
                """
                UPDATE users
                SET last_weekly_summary_key = ?,
                    updated_at = ?
                WHERE telegram_user_id = ?
                """,
                (week_key, now, telegram_user_id),
            )
            await conn.commit()

    async def update_user_weekly_summary(
        self,
        telegram_user_id: int,
        *,
        enabled: bool | None = None,
        day_of_week: int | None = None,
        hour: int | None = None,
        minute: int | None = None,
        reset_schedule: bool = False,
    ) -> UserRecord:
        """Update per-user weekly summary toggle and/or custom local day and time."""
        fields: list[str] = ["updated_at = ?"]
        values: list[Any] = [_iso(_utc_now())]

        if enabled is not None:
            fields.append("weekly_summary_enabled = ?")
            values.append(1 if enabled else 0)
        if reset_schedule:
            fields.extend(
                [
                    "weekly_summary_enabled = 0",
                    "weekly_summary_day_of_week = NULL",
                    "weekly_summary_hour = NULL",
                    "weekly_summary_minute = NULL",
                ]
            )
        else:
            if day_of_week is not None:
                if not 0 <= day_of_week <= 6:
                    raise ValueError("day_of_week must be between 0 and 6.")
                fields.append("weekly_summary_day_of_week = ?")
                values.append(day_of_week)
            if hour is not None:
                if not 0 <= hour <= 23:
                    raise ValueError("hour must be between 0 and 23.")
                fields.append("weekly_summary_hour = ?")
                values.append(hour)
            if minute is not None:
                if not 0 <= minute <= 59:
                    raise ValueError("minute must be between 0 and 59.")
                fields.append("weekly_summary_minute = ?")
                values.append(minute)

        values.append(telegram_user_id)
        sql = f"UPDATE users SET {', '.join(fields)} WHERE telegram_user_id = ?"
        async with self._connect() as conn:
            await conn.execute(sql, values)
            await conn.commit()
        user = await self.get_user(telegram_user_id)
        assert user is not None
        return user

    # ------------------------------------------------------------------
    # Per-user BYOK LLM Config
    # ------------------------------------------------------------------
    async def save_user_llm_config(self, telegram_user_id: int, config: UserLLMConfig) -> None:
        """Encrypt and persist a user's BYOK LLM configuration."""
        now = _iso(_utc_now())
        encrypted_key = self._encrypt(config.api_key.get_secret_value())
        fallbacks_json = json.dumps(config.fallback_models)
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO user_llm_config (
                    telegram_user_id, provider, api_key_encrypted,
                    default_model, fast_model, coach_model, fallback_models_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET
                    provider = excluded.provider,
                    api_key_encrypted = excluded.api_key_encrypted,
                    default_model = excluded.default_model,
                    fast_model = excluded.fast_model,
                    coach_model = excluded.coach_model,
                    fallback_models_json = excluded.fallback_models_json,
                    updated_at = excluded.updated_at
                """,
                (
                    telegram_user_id,
                    config.provider.value,
                    encrypted_key,
                    config.default_model,
                    config.fast_model,
                    config.coach_model,
                    fallbacks_json,
                    now,
                ),
            )
            await conn.commit()

    async def get_user_llm_config(self, telegram_user_id: int) -> UserLLMConfig | None:
        """Load and decrypt a user's BYOK LLM configuration, or None if not configured."""
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_llm_config WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            if not row:
                return None
            decrypted_key = self._decrypt(str(row["api_key_encrypted"]))
            return UserLLMConfig(
                provider=AllowedProvider(str(row["provider"])),
                api_key=SecretStr(decrypted_key),
                default_model=str(row["default_model"]),
                fast_model=str(row["fast_model"]),
                coach_model=str(row["coach_model"]),
                fallback_models=list(json.loads(str(row["fallback_models_json"] or "[]"))),
            )

    async def delete_user_llm_config(self, telegram_user_id: int) -> bool:
        """Delete a user's stored BYOK LLM configuration."""
        async with self._connect() as conn:
            cur = await conn.execute(
                "DELETE FROM user_llm_config WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            await conn.commit()
            return cur.rowcount > 0

    async def has_user_llm_config(self, telegram_user_id: int) -> bool:
        """Return True if the user has a stored BYOK LLM configuration."""
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT 1 FROM user_llm_config WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            return await cur.fetchone() is not None

    # ------------------------------------------------------------------
    # OAuth states & tokens
    # ------------------------------------------------------------------
    async def mark_privacy_accepted(self, telegram_user_id: int) -> UserRecord:
        """Record explicit user acceptance of the privacy and non-medical notice."""
        now = _iso(_utc_now())
        async with self._connect() as conn:
            await conn.execute(
                """
                UPDATE users
                SET privacy_accepted_at = COALESCE(privacy_accepted_at, ?),
                    updated_at = ?
                WHERE telegram_user_id = ?
                """,
                (now, now, telegram_user_id),
            )
            await conn.commit()
        user = await self.get_user(telegram_user_id)
        if user is None:
            raise ValueError(f"Unknown user: {telegram_user_id}")
        return user

    async def save_oauth_state(
        self,
        state: str,
        telegram_user_id: int,
        ttl_minutes: int = 15,
    ) -> None:
        """Persist a short-lived OAuth CSRF state hash bound to a specific Telegram user."""
        expires_at = _iso(_utc_now() + timedelta(minutes=ttl_minutes))
        state_hash = hash_oauth_state(state)
        async with self._connect() as conn:
            await conn.execute("DELETE FROM oauth_states WHERE expires_at < ?", (_iso(_utc_now()),))
            await conn.execute(
                "INSERT OR REPLACE INTO oauth_states (state, telegram_user_id, expires_at) VALUES (?, ?, ?)",
                (state_hash, telegram_user_id, expires_at),
            )
            await conn.commit()

    async def consume_oauth_state(self, state: str) -> int | None:
        """Consume a one-time OAuth state and return its bound telegram_user_id if unexpired."""
        if not state:
            return None
        now = _iso(_utc_now())
        state_hash = hash_oauth_state(state)
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT state, telegram_user_id, expires_at FROM oauth_states WHERE state = ?",
                (state_hash,),
            )
            row = await cur.fetchone()
            if not row:
                return None
            await conn.execute("DELETE FROM oauth_states WHERE state = ?", (state_hash,))
            await conn.commit()
            if str(row["expires_at"]) < now:
                return None
            return int(row["telegram_user_id"])

    async def save_oauth_tokens(
        self,
        telegram_user_id: int,
        *,
        access_token: str,
        refresh_token: str,
        expires_in_seconds: int,
        scope: str,
        reset_refresh_issued_at: bool = True,
    ) -> None:
        """Encrypt and persist Google Health OAuth tokens for a single user."""
        now = _utc_now()
        expires_at = now + timedelta(seconds=max(expires_in_seconds - 60, 30))
        existing = await self.get_oauth_tokens(telegram_user_id)

        if reset_refresh_issued_at or existing is None:
            refresh_issued_at = now
            expiry_alert_sent = 0
        else:
            refresh_issued_at = existing.refresh_issued_at
            expiry_alert_sent = 1 if existing.expiry_alert_sent else 0

        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO oauth_tokens (
                    telegram_user_id, access_token, refresh_token, expires_at,
                    refresh_issued_at, scope, expiry_alert_sent, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET
                    access_token = excluded.access_token,
                    refresh_token = excluded.refresh_token,
                    expires_at = excluded.expires_at,
                    refresh_issued_at = excluded.refresh_issued_at,
                    scope = excluded.scope,
                    expiry_alert_sent = excluded.expiry_alert_sent,
                    updated_at = excluded.updated_at
                """,
                (
                    telegram_user_id,
                    self._encrypt(access_token),
                    self._encrypt(refresh_token),
                    _iso(expires_at),
                    _iso(refresh_issued_at),
                    scope,
                    expiry_alert_sent,
                    _iso(now),
                ),
            )
            await conn.commit()

    def _row_to_oauth_record(self, row: aiosqlite.Row) -> OAuthTokenRecord:
        return OAuthTokenRecord(
            telegram_user_id=int(row["telegram_user_id"]),
            access_token=self._decrypt(str(row["access_token"])),
            refresh_token=self._decrypt(str(row["refresh_token"])),
            expires_at=_parse_iso(str(row["expires_at"])) or _utc_now(),
            refresh_issued_at=_parse_iso(str(row["refresh_issued_at"])) or _utc_now(),
            scope=str(row["scope"]),
            expiry_alert_sent=bool(row["expiry_alert_sent"]),
        )

    async def get_oauth_tokens(self, telegram_user_id: int) -> OAuthTokenRecord | None:
        """Retrieve and decrypt OAuth tokens for a specific user."""
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM oauth_tokens WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            if not row:
                return None
            return self._row_to_oauth_record(row)

    async def delete_oauth_tokens(self, telegram_user_id: int) -> bool:
        """Remove OAuth tokens and pending OAuth states for a user."""
        async with self._connect() as conn:
            await conn.execute(
                "DELETE FROM oauth_states WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            cur = await conn.execute(
                "DELETE FROM oauth_tokens WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            await conn.commit()
            return cur.rowcount > 0

    async def list_connected_oauth_users(self) -> list[tuple[UserRecord, OAuthTokenRecord]]:
        """List all users with connected Google Health OAuth tokens."""
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                SELECT
                    u.telegram_user_id AS u_telegram_user_id,
                    u.username AS u_username,
                    u.display_name AS u_display_name,
                    u.role AS u_role,
                    u.language_code AS u_language_code,
                    u.language_name AS u_language_name,
                    u.iana_timezone AS u_iana_timezone,
                    u.weekly_summary_enabled AS u_weekly_summary_enabled,
                    u.weekly_summary_day_of_week AS u_weekly_summary_day_of_week,
                    u.weekly_summary_hour AS u_weekly_summary_hour,
                    u.weekly_summary_minute AS u_weekly_summary_minute,
                    u.last_weekly_summary_key AS u_last_weekly_summary_key,
                    u.privacy_accepted_at AS u_privacy_accepted_at,
                    u.created_at AS u_created_at,
                    u.updated_at AS u_updated_at,
                    t.telegram_user_id,
                    t.access_token,
                    t.refresh_token,
                    t.expires_at,
                    t.refresh_issued_at,
                    t.scope,
                    t.expiry_alert_sent
                FROM oauth_tokens t
                INNER JOIN users u ON u.telegram_user_id = t.telegram_user_id
                ORDER BY u.created_at ASC
                """
            )
            rows = await cur.fetchall()
            results: list[tuple[UserRecord, OAuthTokenRecord]] = []
            for row in rows:
                user = UserRecord(
                    telegram_user_id=int(row["u_telegram_user_id"]),
                    username=self._decrypt_optional(row["u_username"]),
                    display_name=self._decrypt_optional(row["u_display_name"]),
                    role=str(row["u_role"]),
                    language_code=str(row["u_language_code"]) if row["u_language_code"] else None,
                    language_name=str(row["u_language_name"]) if row["u_language_name"] else None,
                    iana_timezone=str(row["u_iana_timezone"]) if row["u_iana_timezone"] else None,
                    weekly_summary_enabled=bool(row["u_weekly_summary_enabled"]),
                    weekly_summary_day_of_week=(
                        int(row["u_weekly_summary_day_of_week"])
                        if row["u_weekly_summary_day_of_week"] is not None
                        else None
                    ),
                    weekly_summary_hour=(
                        int(row["u_weekly_summary_hour"])
                        if row["u_weekly_summary_hour"] is not None
                        else None
                    ),
                    weekly_summary_minute=(
                        int(row["u_weekly_summary_minute"])
                        if row["u_weekly_summary_minute"] is not None
                        else None
                    ),
                    last_weekly_summary_key=(
                        str(row["u_last_weekly_summary_key"])
                        if row["u_last_weekly_summary_key"]
                        else None
                    ),
                    privacy_accepted_at=_parse_iso(
                        str(row["u_privacy_accepted_at"]) if row["u_privacy_accepted_at"] else None
                    ),
                    created_at=_parse_iso(str(row["u_created_at"])) or _utc_now(),
                    updated_at=_parse_iso(str(row["u_updated_at"])) or _utc_now(),
                )
                results.append((user, self._row_to_oauth_record(row)))
            return results

    async def mark_oauth_expiry_alert_sent(self, telegram_user_id: int) -> None:
        """Mark the 6-day Testing-mode OAuth expiry alert as sent for a user."""
        async with self._connect() as conn:
            await conn.execute(
                "UPDATE oauth_tokens SET expiry_alert_sent = 1 WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            await conn.commit()

    # ------------------------------------------------------------------
    # Meal drafts
    # ------------------------------------------------------------------
    async def create_meal_draft(
        self,
        *,
        telegram_user_id: int,
        chat_id: int,
        granularity_mode: str,
        draft_json: str,
        message_history_json: str | None,
        media_paths: list[str],
        ttl_minutes: int = 30,
        expire_previous: bool = True,
    ) -> MealDraftRecord:
        now = _utc_now()
        expires_at = now + timedelta(minutes=ttl_minutes)
        async with self._connect() as conn:
            if expire_previous:
                # Expire any previous active drafts for this user
                await conn.execute(
                    """
                    UPDATE meal_drafts
                    SET status = 'expired', updated_at = ?
                    WHERE telegram_user_id = ? AND status = 'active'
                    """,
                    (_iso(now), telegram_user_id),
                )
            cur = await conn.execute(
                """
                INSERT INTO meal_drafts (
                    telegram_user_id, chat_id, status, granularity_mode,
                    draft_json, message_history_json, media_paths_json,
                    created_at, updated_at, expires_at
                ) VALUES (?, ?, 'active', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    telegram_user_id,
                    chat_id,
                    granularity_mode,
                    self._encrypt(draft_json),
                    self._encrypt_optional(message_history_json),
                    self._encrypt(json.dumps(media_paths)),
                    _iso(now),
                    _iso(now),
                    _iso(expires_at),
                ),
            )
            draft_id = int(cur.lastrowid)
            await conn.commit()
        record = await self.get_meal_draft(draft_id)
        assert record is not None
        return record

    def _row_to_draft(self, row: aiosqlite.Row) -> MealDraftRecord:
        return MealDraftRecord(
            id=int(row["id"]),
            telegram_user_id=int(row["telegram_user_id"]),
            chat_id=int(row["chat_id"]),
            preview_message_id=(
                int(row["preview_message_id"]) if row["preview_message_id"] is not None else None
            ),
            status=str(row["status"]),
            granularity_mode=str(row["granularity_mode"]),
            draft_json=self._decrypt(str(row["draft_json"])),
            message_history_json=(
                self._decrypt(str(row["message_history_json"]))
                if row["message_history_json"]
                else None
            ),
            media_paths=self._decrypt_json_list(row["media_paths_json"]),
            created_at=_parse_iso(str(row["created_at"])) or _utc_now(),
            updated_at=_parse_iso(str(row["updated_at"])) or _utc_now(),
            expires_at=_parse_iso(str(row["expires_at"])) or _utc_now(),
        )

    async def get_meal_draft(self, draft_id: int) -> MealDraftRecord | None:
        async with self._connect() as conn:
            cur = await conn.execute("SELECT * FROM meal_drafts WHERE id = ?", (draft_id,))
            row = await cur.fetchone()
            return self._row_to_draft(row) if row else None

    async def get_active_meal_draft(self, telegram_user_id: int) -> MealDraftRecord | None:
        now = _iso(_utc_now())
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM meal_drafts
                WHERE telegram_user_id = ? AND status = 'active' AND expires_at > ?
                ORDER BY updated_at DESC LIMIT 1
                """,
                (telegram_user_id, now),
            )
            row = await cur.fetchone()
            return self._row_to_draft(row) if row else None

    async def update_meal_draft(
        self,
        draft_id: int,
        *,
        preview_message_id: int | None = None,
        status: str | None = None,
        granularity_mode: str | None = None,
        draft_json: str | None = None,
        message_history_json: str | None = None,
        media_paths: list[str] | None = None,
        ttl_minutes: int | None = None,
    ) -> None:
        fields: list[str] = ["updated_at = ?"]
        now = _utc_now()
        values: list[Any] = [_iso(now)]

        if preview_message_id is not None:
            fields.append("preview_message_id = ?")
            values.append(preview_message_id)
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if granularity_mode is not None:
            fields.append("granularity_mode = ?")
            values.append(granularity_mode)
        if draft_json is not None:
            fields.append("draft_json = ?")
            values.append(self._encrypt(draft_json))
        if message_history_json is not None:
            fields.append("message_history_json = ?")
            values.append(self._encrypt(message_history_json))
        if media_paths is not None:
            fields.append("media_paths_json = ?")
            values.append(self._encrypt(json.dumps(media_paths)))
        if ttl_minutes is not None:
            fields.append("expires_at = ?")
            values.append(_iso(now + timedelta(minutes=ttl_minutes)))

        values.append(draft_id)
        sql = f"UPDATE meal_drafts SET {', '.join(fields)} WHERE id = ?"
        async with self._connect() as conn:
            await conn.execute(sql, values)
            await conn.commit()

    async def delete_meal_draft(self, draft_id: int) -> bool:
        """Delete a meal draft row immediately (ON DELETE SET NULL preserves logged_entries)."""
        async with self._connect() as conn:
            cur = await conn.execute("DELETE FROM meal_drafts WHERE id = ?", (draft_id,))
            await conn.commit()
            return cur.rowcount > 0

    async def _purge_meal_drafts_in_conn(
        self,
        conn: aiosqlite.Connection,
        *,
        now_iso: str,
        protected_draft_ids: set[int] | None = None,
    ) -> tuple[list[str], int]:
        """Collect residual media paths and delete expired or finalized meal_drafts rows."""
        protected = sorted(protected_draft_ids) if protected_draft_ids else []
        protection_clause = ""
        params: list[Any] = [now_iso]
        if protected:
            placeholders = ",".join("?" for _ in protected)
            protection_clause = f" AND id NOT IN ({placeholders})"
            params.extend(protected)

        cur = await conn.execute(
            f"""
            SELECT id, media_paths_json FROM meal_drafts
            WHERE (status = 'active' AND expires_at <= ?{protection_clause})
               OR status IN ('saved', 'cancelled', 'expired')
            """,
            params,
        )
        rows = await cur.fetchall()
        paths: list[str] = []
        ids: list[int] = []
        for row in rows:
            ids.append(int(row["id"]))
            paths.extend(self._decrypt_json_list(row["media_paths_json"]))

        deleted_count = 0
        for start in range(0, len(ids), _SQLITE_DELETE_CHUNK_SIZE):
            chunk = ids[start : start + _SQLITE_DELETE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            del_cur = await conn.execute(
                f"DELETE FROM meal_drafts WHERE id IN ({placeholders})",
                chunk,
            )
            deleted_count += del_cur.rowcount

        return paths, deleted_count

    async def _purge_logged_entries_in_conn(
        self,
        conn: aiosqlite.Connection,
        *,
        now_dt: datetime,
        retention_days: int,
    ) -> int:
        """Delete logged_entries older than retention_days."""
        cutoff = _iso(now_dt - timedelta(days=max(retention_days, 1)))
        cur = await conn.execute(
            "DELETE FROM logged_entries WHERE created_at <= ?",
            (cutoff,),
        )
        return cur.rowcount

    async def _purge_invite_tokens_in_conn(
        self,
        conn: aiosqlite.Connection,
        *,
        now_dt: datetime,
        retention_days: int = INVITE_TOKEN_PURGE_DAYS,
    ) -> int:
        """Delete expired or used invite_tokens older than retention_days."""
        cutoff = _iso(now_dt - timedelta(days=max(retention_days, 1)))
        cur = await conn.execute(
            """
            DELETE FROM invite_tokens
            WHERE (used_by IS NULL AND expires_at <= ?)
               OR (used_by IS NOT NULL AND COALESCE(used_at, created_at) <= ?)
            """,
            (cutoff, cutoff),
        )
        return cur.rowcount

    async def _purge_oauth_states_in_conn(
        self,
        conn: aiosqlite.Connection,
        *,
        now_iso: str,
    ) -> int:
        """Delete expired OAuth CSRF state tokens."""
        cur = await conn.execute(
            "DELETE FROM oauth_states WHERE expires_at <= ?",
            (now_iso,),
        )
        return cur.rowcount

    async def expire_and_collect_stale_media(
        self,
        *,
        protected_draft_ids: set[int] | None = None,
    ) -> list[str]:
        """Delete expired or finalized drafts and return any residual media paths for deletion."""
        now_iso = _iso(_utc_now())
        async with self._connect() as conn:
            paths, _ = await self._purge_meal_drafts_in_conn(
                conn,
                now_iso=now_iso,
                protected_draft_ids=protected_draft_ids,
            )
            await conn.commit()
            return paths

    async def run_periodic_cleanup(
        self,
        *,
        protected_draft_ids: set[int] | None = None,
        undo_retention_days: int = 7,
        invite_retention_days: int = INVITE_TOKEN_PURGE_DAYS,
    ) -> CleanupStats:
        """Purge expired/finalized drafts, stale undo entries, old invites, and expired OAuth states."""
        now_dt = _utc_now()
        now_iso = _iso(now_dt)
        async with self._connect() as conn:
            stale_paths, deleted_drafts = await self._purge_meal_drafts_in_conn(
                conn,
                now_iso=now_iso,
                protected_draft_ids=protected_draft_ids,
            )
            deleted_logged = await self._purge_logged_entries_in_conn(
                conn,
                now_dt=now_dt,
                retention_days=undo_retention_days,
            )
            deleted_invites = await self._purge_invite_tokens_in_conn(
                conn,
                now_dt=now_dt,
                retention_days=invite_retention_days,
            )
            deleted_states = await self._purge_oauth_states_in_conn(
                conn,
                now_iso=now_iso,
            )
            await conn.commit()
        return CleanupStats(
            stale_media_paths=stale_paths,
            deleted_drafts=deleted_drafts,
            deleted_logged_entries=deleted_logged,
            deleted_invite_tokens=deleted_invites,
            deleted_oauth_states=deleted_states,
        )

    # ------------------------------------------------------------------
    # Logged entries (Undo support)
    # ------------------------------------------------------------------
    async def create_logged_entry(
        self,
        *,
        draft_id: int | None,
        telegram_user_id: int,
        data_type: str,
        resource_names: list[str],
        summary_text: str,
    ) -> LoggedEntryRecord:
        now = _utc_now()
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                INSERT INTO logged_entries (
                    draft_id, telegram_user_id, data_type,
                    resource_names_json, summary_text, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    draft_id,
                    telegram_user_id,
                    data_type,
                    self._encrypt(json.dumps(resource_names)),
                    self._encrypt(summary_text),
                    _iso(now),
                ),
            )
            entry_id = int(cur.lastrowid)
            await conn.commit()
        entry = await self.get_logged_entry(entry_id)
        assert entry is not None
        return entry

    async def get_logged_entry(self, entry_id: int) -> LoggedEntryRecord | None:
        async with self._connect() as conn:
            cur = await conn.execute("SELECT * FROM logged_entries WHERE id = ?", (entry_id,))
            row = await cur.fetchone()
            if not row:
                return None
            return LoggedEntryRecord(
                id=int(row["id"]),
                draft_id=int(row["draft_id"]) if row["draft_id"] is not None else None,
                telegram_user_id=int(row["telegram_user_id"]),
                data_type=str(row["data_type"]),
                resource_names=self._decrypt_json_list(row["resource_names_json"]),
                summary_text=self._decrypt(str(row["summary_text"])),
                created_at=_parse_iso(str(row["created_at"])) or _utc_now(),
            )

    async def delete_logged_entry(self, entry_id: int) -> bool:
        """Delete a logged_entries row immediately after successful Undo."""
        async with self._connect() as conn:
            cur = await conn.execute("DELETE FROM logged_entries WHERE id = ?", (entry_id,))
            await conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # User profile & Coach short memory
    # ------------------------------------------------------------------
    async def get_user_profile(self, telegram_user_id: int) -> UserProfileRecord | None:
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_profile WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            if not row:
                return None
            return UserProfileRecord(
                telegram_user_id=int(row["telegram_user_id"]),
                goal=self._decrypt(str(row["goal"])),
                dietary_preferences=self._decrypt(str(row["dietary_preferences"])),
                restrictions=self._decrypt(str(row["restrictions"])),
                notes=self._decrypt(str(row["notes"])),
                updated_at=_parse_iso(str(row["updated_at"])) or _utc_now(),
            )

    async def upsert_user_profile(
        self,
        telegram_user_id: int,
        *,
        goal: str | None = None,
        dietary_preferences: str | None = None,
        restrictions: str | None = None,
        notes: str | None = None,
    ) -> UserProfileRecord:
        existing = await self.get_user_profile(telegram_user_id)
        now = _iso(_utc_now())
        new_goal = goal if goal is not None else (existing.goal if existing else "")
        new_prefs = (
            dietary_preferences
            if dietary_preferences is not None
            else (existing.dietary_preferences if existing else "")
        )
        new_restr = (
            restrictions
            if restrictions is not None
            else (existing.restrictions if existing else "")
        )
        new_notes = notes if notes is not None else (existing.notes if existing else "")

        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO user_profile (
                    telegram_user_id, goal, dietary_preferences, restrictions, notes, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET
                    goal = excluded.goal,
                    dietary_preferences = excluded.dietary_preferences,
                    restrictions = excluded.restrictions,
                    notes = excluded.notes,
                    updated_at = excluded.updated_at
                """,
                (
                    telegram_user_id,
                    self._encrypt(new_goal),
                    self._encrypt(new_prefs),
                    self._encrypt(new_restr),
                    self._encrypt(new_notes),
                    now,
                ),
            )
            await conn.commit()
        profile = await self.get_user_profile(telegram_user_id)
        assert profile is not None
        return profile

    async def get_coach_messages_json(self, telegram_user_id: int) -> str | None:
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT messages_json FROM coach_messages WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            return self._decrypt(str(row["messages_json"])) if row else None

    async def save_coach_messages_json(self, telegram_user_id: int, messages_json: str) -> None:
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO coach_messages (telegram_user_id, messages_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET
                    messages_json = excluded.messages_json,
                    updated_at = excluded.updated_at
                """,
                (telegram_user_id, self._encrypt(messages_json), _iso(_utc_now())),
            )
            await conn.commit()
