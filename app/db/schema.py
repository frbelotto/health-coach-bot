"""SQLite schema DDL and startup encryption-key verification."""

from collections.abc import Callable

import aiosqlite

from app.db.crypto import ENCRYPTED_COLUMN_SPECS, FERNET_PREFIX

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

CREATE TABLE IF NOT EXISTS telemetry_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_user_id INTEGER,
    event_type TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'error', 'retry_queued', 'fallback')),
    latency_ms INTEGER,
    provider TEXT,
    model_name TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    error_kind TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (telegram_user_id) REFERENCES users(telegram_user_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_telemetry_events_created_type
    ON telemetry_events (created_at, event_type);

CREATE INDEX IF NOT EXISTS idx_telemetry_events_user_created
    ON telemetry_events (telegram_user_id, created_at);
"""


async def _verify_existing_ciphertext_key(
    conn: aiosqlite.Connection,
    decrypt: Callable[[str], str],
) -> None:
    """Verify ``TOKEN_ENCRYPTION_KEY`` against existing ``fernet:`` samples on startup."""
    for table, _pk_col, columns in ENCRYPTED_COLUMN_SPECS:
        for col in columns:
            cur = await conn.execute(
                f"SELECT {col} FROM {table} WHERE substr({col}, 1, 7) = ? LIMIT 1",
                (FERNET_PREFIX,),
            )
            row = await cur.fetchone()
            if row is not None:
                decrypt(str(row[col]))


async def init_schema_and_verify_key(
    conn: aiosqlite.Connection,
    *,
    decrypt: Callable[[str], str],
) -> None:
    """Enable WAL, create missing tables, and verify ``TOKEN_ENCRYPTION_KEY``."""
    await conn.execute("PRAGMA journal_mode=WAL;")
    await conn.executescript(SCHEMA_SQL)
    await conn.commit()
    await _verify_existing_ciphertext_key(conn, decrypt)
