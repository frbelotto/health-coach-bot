"""SQLite schema DDL, additive migrations, and startup encryption migration."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import aiosqlite

from app.db.crypto import _ENCRYPTED_COLUMN_SPECS, _FERNET_PREFIX, _SHA256_HEX_RE
from app.db.models import _SQLITE_DELETE_CHUNK_SIZE

logger = logging.getLogger(__name__)

_SCHEMA_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("users", "last_announced_at", "TEXT"),
    ("users", "coach_persona", "TEXT NOT NULL DEFAULT 'gentle_nutritionist'"),
    ("users", "coach_custom_prompt", "TEXT"),
    ("users", "coach_history_feedback_enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "coach_life_impact_enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("logged_entries", "coach_tip", "TEXT NOT NULL DEFAULT ''"),
    ("logged_entries", "meal_type", "TEXT NOT NULL DEFAULT ''"),
    ("user_profile", "routine_and_training", "TEXT NOT NULL DEFAULT ''"),
    ("user_profile", "active_plan", "TEXT NOT NULL DEFAULT ''"),
)

SCHEMA_SQL = """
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
    updated_at TEXT NOT NULL,
    last_announced_at TEXT,
    coach_persona TEXT NOT NULL DEFAULT 'gentle_nutritionist',
    coach_custom_prompt TEXT,
    coach_history_feedback_enabled INTEGER NOT NULL DEFAULT 0,
    coach_life_impact_enabled INTEGER NOT NULL DEFAULT 0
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
    coach_tip TEXT NOT NULL DEFAULT '',
    meal_type TEXT NOT NULL DEFAULT '',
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
    routine_and_training TEXT NOT NULL DEFAULT '',
    active_plan TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (telegram_user_id) REFERENCES users(telegram_user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS coach_messages (
    telegram_user_id INTEGER PRIMARY KEY,
    messages_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    FOREIGN KEY (telegram_user_id) REFERENCES users(telegram_user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS pending_announcements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_user_id INTEGER NOT NULL,
    message_text TEXT NOT NULL,
    deliver_after TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (telegram_user_id) REFERENCES users(telegram_user_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_pending_announcements_due
    ON pending_announcements (deliver_after ASC);
"""


async def _run_schema_migrations(conn: aiosqlite.Connection) -> None:
    """Apply idempotent additive column migrations for pre-existing SQLite databases.

    Constraints:
        - Must only issue additive ``ALTER TABLE ... ADD COLUMN`` statements.
        - Must execute strictly before ``_verify_existing_ciphertext_key()``.
    """
    existing_cols_by_table: dict[str, set[str]] = {}
    for table, column, col_spec in _SCHEMA_MIGRATIONS:
        if table not in existing_cols_by_table:
            cur = await conn.execute(f"PRAGMA table_info({table})")
            rows = await cur.fetchall()
            existing_cols_by_table[table] = {str(r["name"]) for r in rows}
        if column not in existing_cols_by_table[table]:
            await conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_spec}")
            existing_cols_by_table[table].add(column)


async def _verify_existing_ciphertext_key(
    conn: aiosqlite.Connection,
    decrypt: Callable[[str], str],
) -> None:
    """Verify ``TOKEN_ENCRYPTION_KEY`` against existing ``fernet:`` samples before migrating."""
    for table, _pk_col, columns in _ENCRYPTED_COLUMN_SPECS:
        for col in columns:
            cur = await conn.execute(
                f"SELECT {col} FROM {table} WHERE substr({col}, 1, 7) = ? LIMIT 1",
                (_FERNET_PREFIX,),
            )
            row = await cur.fetchone()
            if row is not None:
                decrypt(str(row[col]))


async def _migrate_plaintext_fields_in_conn(
    conn: aiosqlite.Connection,
    encrypt: Callable[[str], str],
) -> tuple[dict[str, int], int]:
    """Idempotently encrypt legacy plaintext columns and purge non-hashed OAuth states.

    Constraints:
        - Preserves ``NULL``, empty strings, and existing ``fernet:`` ciphertexts.
        - Never logs user IDs or field values; returns aggregate counts only.
    """
    migrated_counts: dict[str, int] = {}
    for table, pk_col, columns in _ENCRYPTED_COLUMN_SPECS:
        where_clause = " OR ".join(
            f"({col} IS NOT NULL AND {col} != '' AND substr({col}, 1, 7) != ?)" for col in columns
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
                    encrypted_values.append(encrypt(str(val)))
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


async def init_schema_and_migrate(
    conn: aiosqlite.Connection,
    *,
    encrypt: Callable[[str], str],
    decrypt: Callable[[str], str],
) -> None:
    """Create tables, run additive migrations, verify key, and encrypt legacy plaintext rows."""
    await conn.execute("PRAGMA journal_mode=WAL;")
    await conn.executescript(SCHEMA_SQL)
    await conn.commit()
    await _run_schema_migrations(conn)
    await conn.commit()
    await _verify_existing_ciphertext_key(conn, decrypt)
    migrated_counts, purged_states = await _migrate_plaintext_fields_in_conn(conn, encrypt)
    await conn.commit()
    if migrated_counts or purged_states > 0:
        await conn.execute("VACUUM;")
        await conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        logger.info(
            "Completed startup SQLite encryption migration (tables=%s, purged_legacy_oauth_states=%d)",
            migrated_counts,
            purged_states,
        )
