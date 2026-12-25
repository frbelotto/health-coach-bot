from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from cryptography.fernet import Fernet

from app.db import Database, hash_oauth_state
from app.i18n.service import I18nService
from app.llm_types import AllowedProvider, UserLLMConfig
from app.main import _handle_telegram_error
from app.telegram.callbacks import handle_callback_query
from app.telegram.features.admin_users import cmd_invite, cmd_revoke, cmd_users
from tests.conftest import (
    TEST_FERNET_KEY,
    RecordingBot,
    make_callback_update,
    make_context,
    make_db,
    make_test_settings,
    make_update,
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _scan_db_files_for_markers(db_path: Path, markers: list[str]) -> dict[str, list[str]]:
    findings: dict[str, list[str]] = {}
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        if not candidate.exists():
            continue
        raw_bytes = candidate.read_bytes()
        hits = [m for m in markers if m.encode("utf-8") in raw_bytes]
        if hits:
            findings[candidate.name] = hits
    return findings


async def _seed_all_encrypted_tables(db: Database) -> tuple[int, str, list[str]]:
    secrets = {
        "admin_username": "admin_handle_secret",
        "admin_display": "Admin Full Name Secret",
        "member_username": "member_handle_secret",
        "member_display": "Member Full Name Secret",
        "invite_label": "Mom Invite Label Secret",
        "goal": "Lose 5kg safely secret goal",
        "prefs": "Mediterranean high-protein secret",
        "restr": "Severe peanut allergy secret",
        "notes": "Trains 5x per week secret",
        "routine": "3x/week 30m resistance secret",
        "active_plan": "1950 kcal 150g protein secret",
        "custom_persona": "Direct pirate nutrition coach secret",
        "coach_tip": "Add 30g whey after workout secret",
        "pending_ann": "Queued maintenance announcement secret",
        "coach_json": "Coach secret blood sugar question",
        "draft_json": "Grilled salmon quinoa secret",
        "history_json": "Refine olive oil portion secret",
        "summary_text": "Logged grilled salmon 540 kcal secret",
        "resource_name": "users/me/dataTypes/nutrition/dataPoints/secret-dp-123",
        "oauth_acc": "ya29.secret-oauth-access-token",
        "oauth_ref": "1//0g-secret-oauth-refresh-token",
        "byok_key": "AIzaSecretByokKeyValue12345",
        "oauth_state": "raw-oauth-csrf-state-secret",
    }
    await db.ensure_admin_user(
        100, username=secrets["admin_username"], display_name=secrets["admin_display"]
    )
    raw_token, _ = await db.create_invite_token(
        created_by=100, label=secrets["invite_label"], ttl_days=7
    )
    status, _ = await db.redeem_invite_token(
        raw_token,
        telegram_user_id=200,
        username=secrets["member_username"],
        display_name=secrets["member_display"],
        max_users=10,
    )
    assert status == "ok"

    await db.upsert_user_profile(
        200,
        goal=secrets["goal"],
        dietary_preferences=secrets["prefs"],
        restrictions=secrets["restr"],
        notes=secrets["notes"],
        routine_and_training=secrets["routine"],
        active_plan=secrets["active_plan"],
    )
    await db.update_user_coach_settings(
        200, persona="custom", custom_prompt=secrets["custom_persona"]
    )
    await db.save_coach_messages_json(
        200, json.dumps([{"role": "user", "text": secrets["coach_json"]}])
    )
    draft = await db.create_meal_draft(
        telegram_user_id=200,
        chat_id=200,
        granularity_mode="grouped",
        draft_json=json.dumps({"meal": secrets["draft_json"]}),
        message_history_json=json.dumps([{"part": secrets["history_json"]}]),
    )
    await db.create_logged_entry(
        draft_id=draft.id,
        telegram_user_id=200,
        data_type="nutrition-log",
        resource_names=[secrets["resource_name"]],
        summary_text=secrets["summary_text"],
        coach_tip=secrets["coach_tip"],
        meal_type="LUNCH",
    )
    await db.enqueue_pending_announcement(
        telegram_user_id=200,
        message_text=secrets["pending_ann"],
        deliver_after=datetime.now(UTC) + timedelta(hours=2),
    )
    await db.save_oauth_tokens(
        200,
        access_token=secrets["oauth_acc"],
        refresh_token=secrets["oauth_ref"],
        expires_in_seconds=3600,
        scope="nutrition.readonly",
    )
    await db.save_user_llm_config(
        200, UserLLMConfig.from_preset(AllowedProvider.GOOGLE, secrets["byok_key"])
    )
    await db.save_oauth_state(secrets["oauth_state"], 200, ttl_minutes=15)
    return draft.id, secrets["oauth_state"], list(secrets.values())


@pytest.mark.asyncio
async def test_raw_sqlite_columns_are_fernet_encrypted_and_secure_delete_enabled(
    tmp_path: Path,
) -> None:
    """Confirm all personal, health, conversation, and identity columns store ciphertext."""
    db_path = tmp_path / "data" / "health_coach.db"
    db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    draft_id, oauth_state, _markers = await _seed_all_encrypted_tables(db)

    async with db._connect() as conn:
        secure_del_row = await (await conn.execute("PRAGMA secure_delete;")).fetchone()
        assert secure_del_row is not None and int(secure_del_row[0]) == 1
        u_row = await (
            await conn.execute(
                "SELECT username, display_name, coach_custom_prompt FROM users WHERE telegram_user_id = 200"
            )
        ).fetchone()
        inv_row = await (await conn.execute("SELECT label FROM invite_tokens")).fetchone()
        prof_row = await (
            await conn.execute(
                "SELECT goal, dietary_preferences, restrictions, notes, routine_and_training, active_plan FROM user_profile WHERE telegram_user_id = 200"
            )
        ).fetchone()
        coach_row = await (
            await conn.execute(
                "SELECT messages_json FROM coach_messages WHERE telegram_user_id = 200"
            )
        ).fetchone()
        draft_row = await (
            await conn.execute(
                "SELECT draft_json, message_history_json FROM meal_drafts WHERE id = ?",
                (draft_id,),
            )
        ).fetchone()
        log_row = await (
            await conn.execute(
                "SELECT summary_text, resource_names_json, coach_tip FROM logged_entries WHERE telegram_user_id = 200"
            )
        ).fetchone()
        pending_ann_row = await (
            await conn.execute(
                "SELECT message_text FROM pending_announcements WHERE telegram_user_id = 200"
            )
        ).fetchone()
        state_row = await (
            await conn.execute("SELECT state FROM oauth_states WHERE telegram_user_id = 200")
        ).fetchone()

    assert u_row is not None and inv_row is not None and prof_row is not None
    assert coach_row is not None and draft_row is not None and log_row is not None
    assert pending_ann_row is not None and state_row is not None
    for row, cols in (
        (u_row, ("username", "display_name", "coach_custom_prompt")),
        (inv_row, ("label",)),
        (
            prof_row,
            (
                "goal",
                "dietary_preferences",
                "restrictions",
                "notes",
                "routine_and_training",
                "active_plan",
            ),
        ),
        (coach_row, ("messages_json",)),
        (draft_row, ("draft_json", "message_history_json")),
        (log_row, ("summary_text", "resource_names_json", "coach_tip")),
        (pending_ann_row, ("message_text",)),
    ):
        for col in cols:
            assert str(row[col]).startswith("fernet:")
    assert _SHA256_RE.fullmatch(str(state_row["state"]))
    assert str(state_row["state"]) == hash_oauth_state(oauth_state)


@pytest.mark.asyncio
async def test_disk_db_and_wal_bytes_contain_zero_plaintext_markers(tmp_path: Path) -> None:
    """Confirm DB, WAL, and SHM files on disk contain zero plaintext PII or health markers."""
    settings = make_test_settings(
        tmp_path,
        telegram_bot_token="123456:TEST_TOKEN",
        database_path=tmp_path / "data" / "health_coach.db",
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    _draft_id, _oauth_state, markers = await _seed_all_encrypted_tables(db)
    async with db._connect() as conn:
        await conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    assert _scan_db_files_for_markers(settings.database_path, markers) == {}


@pytest.mark.asyncio
async def test_oauth_state_sha256_single_use_and_ttl(tmp_path: Path) -> None:
    """Verify oauth_states stores only SHA-256 digests and enforces TTL and single-use."""
    db_path = tmp_path / "oauth_states.db"
    db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)

    await db.save_oauth_state("state-one", 100, ttl_minutes=15)
    assert await db.consume_oauth_state("") is None
    assert await db.consume_oauth_state("state-wrong") is None
    assert await db.consume_oauth_state("state-one") == 100
    assert await db.consume_oauth_state("state-one") is None

    # Expired state is rejected
    await db.save_oauth_state("state-expired", 100, ttl_minutes=15)
    async with db._connect() as conn:
        await conn.execute(
            "UPDATE oauth_states SET expires_at = ? WHERE state = ?",
            (
                (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
                hash_oauth_state("state-expired"),
            ),
        )
        await conn.commit()
    assert await db.consume_oauth_state("state-expired") is None


@pytest.mark.asyncio
async def test_init_idempotency_preserves_existing_ciphertexts(tmp_path: Path) -> None:
    """Running db.init() twice must not double-encrypt or rewrite existing ciphertexts."""
    db_path = tmp_path / "idempotent.db"
    db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100, username="boss", display_name="Boss")
    await db.upsert_user_profile(100, goal="Stay healthy")
    await db.save_coach_messages_json(100, '[{"role": "user", "text": "hi"}]')

    async with db._connect() as conn:
        u_before = await (
            await conn.execute(
                "SELECT username, display_name FROM users WHERE telegram_user_id = 100"
            )
        ).fetchone()
        p_before = await (
            await conn.execute("SELECT goal FROM user_profile WHERE telegram_user_id = 100")
        ).fetchone()
        c_before = await (
            await conn.execute(
                "SELECT messages_json FROM coach_messages WHERE telegram_user_id = 100"
            )
        ).fetchone()

    await db.init()

    async with db._connect() as conn:
        u_after = await (
            await conn.execute(
                "SELECT username, display_name FROM users WHERE telegram_user_id = 100"
            )
        ).fetchone()
        p_after = await (
            await conn.execute("SELECT goal FROM user_profile WHERE telegram_user_id = 100")
        ).fetchone()
        c_after = await (
            await conn.execute(
                "SELECT messages_json FROM coach_messages WHERE telegram_user_id = 100"
            )
        ).fetchone()

    assert u_before is not None and u_after is not None
    assert tuple(u_before) == tuple(u_after)
    assert p_before is not None and p_after is not None
    assert p_before["goal"] == p_after["goal"]
    assert c_before is not None and c_after is not None
    assert c_before["messages_json"] == c_after["messages_json"]

    user = await db.get_user(100)
    assert user is not None and user.username == "boss" and user.display_name == "Boss"
    prof = await db.get_user_profile(100)
    assert prof is not None and prof.goal == "Stay healthy"


@pytest.mark.asyncio
async def test_init_fails_fast_on_wrong_key_without_corrupting_data(
    tmp_path: Path,
) -> None:
    """Wrong TOKEN_ENCRYPTION_KEY must abort db.init() without altering existing rows."""
    key_a = TEST_FERNET_KEY
    key_b = Fernet.generate_key().decode("utf-8")
    db_path = tmp_path / "wrong_key.db"

    db_a = Database(db_path, encryption_key=key_a)
    await db_a.init()
    await db_a.ensure_admin_user(100)
    await db_a.save_oauth_tokens(
        100,
        access_token="acc-key-a",
        refresh_token="ref-key-a",
        expires_in_seconds=3600,
        scope="nutrition.readonly",
    )
    await db_a.upsert_user_profile(100, goal="Existing Goal")

    async with db_a._connect() as conn:
        tok_row = await (
            await conn.execute(
                "SELECT access_token, refresh_token FROM oauth_tokens WHERE telegram_user_id = 100"
            )
        ).fetchone()
        prof_row = await (
            await conn.execute("SELECT goal FROM user_profile WHERE telegram_user_id = 100")
        ).fetchone()
    assert tok_row is not None and prof_row is not None
    raw_ciphertexts = [
        str(tok_row["access_token"]),
        str(tok_row["refresh_token"]),
        str(prof_row["goal"]),
        "acc-key-a",
        "ref-key-a",
        "Existing Goal",
    ]

    db_b = Database(db_path, encryption_key=key_b)
    with pytest.raises(RuntimeError, match="Failed to decrypt") as exc_info:
        await db_b.init()
    err_text = str(exc_info.value)
    for sensitive in raw_ciphertexts:
        assert sensitive not in err_text

    tokens = await db_a.get_oauth_tokens(100)
    assert tokens is not None
    assert tokens.access_token == "acc-key-a"
    profile = await db_a.get_user_profile(100)
    assert profile is not None
    assert profile.goal == "Existing Goal"


@pytest.mark.asyncio
async def test_touch_user_identity_and_ensure_admin_user_stability(tmp_path: Path) -> None:
    """Unchanged identity must not rewrite ciphertext/updated_at; COALESCE preserves existing identity."""
    db = Database(tmp_path / "identity.db", encryption_key=TEST_FERNET_KEY)
    await db.init()

    await db.ensure_admin_user(100, username="boss", display_name="Boss")
    async with db._connect() as conn:
        before = await (
            await conn.execute(
                "SELECT username, display_name, updated_at FROM users WHERE telegram_user_id = 100"
            )
        ).fetchone()

    await db.touch_user_identity(100, username="boss", display_name="Boss")
    async with db._connect() as conn:
        after_same = await (
            await conn.execute(
                "SELECT username, display_name, updated_at FROM users WHERE telegram_user_id = 100"
            )
        ).fetchone()
    assert before is not None and after_same is not None
    assert tuple(before) == tuple(after_same)

    # ensure_admin_user without username/display_name must preserve existing identity
    preserved = await db.ensure_admin_user(100)
    assert preserved.username == "boss"
    assert preserved.display_name == "Boss"

    # Changed identity updates ciphertext cleanly
    await db.touch_user_identity(100, username="boss_updated", display_name="Boss Updated")
    updated = await db.get_user(100)
    assert updated is not None
    assert updated.username == "boss_updated"
    assert updated.display_name == "Boss Updated"


@pytest.mark.asyncio
async def test_invite_and_error_handler_log_hygiene(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify /invite omits plaintext labels and error handler logs only update_id."""
    settings = make_test_settings(
        tmp_path,
        telegram_bot_token="123456:TEST_TOKEN",
        database_path=tmp_path / "data" / "health_coach.db",
    )
    db = await make_db(tmp_path, admin_id=None, db_path=settings.database_path)
    await db.ensure_admin_user(100, username="admin_u", display_name="Admin User")

    invite_ctx = make_context(
        args=["Sensitive", "Friend", "Label"],
        bot=RecordingBot(username="coach_test_bot"),
        settings=settings,
        db=db,
    )
    invite_update = make_update(
        user_id=100, username="admin_u", first_name="Admin", last_name="User"
    )
    caplog.clear()
    caplog.set_level(logging.INFO, logger="app.telegram.features.admin_users")
    await cmd_invite(invite_update, invite_ctx)
    assert "Sensitive Friend Label" not in caplog.text
    assert "has_label=True" in caplog.text

    caplog.clear()
    caplog.set_level(logging.ERROR, logger="app.main")
    sensitive_update = SimpleNamespace(
        update_id=987654,
        message=SimpleNamespace(text="My secret meal and diabetes medication"),
        effective_user=SimpleNamespace(username="secret_tg_handle"),
    )
    await _handle_telegram_error(sensitive_update, SimpleNamespace(error=RuntimeError("boom")))
    assert "update_id=987654" in caplog.text
    assert "My secret meal and diabetes medication" not in caplog.text
    assert "secret_tg_handle" not in caplog.text


@pytest.mark.asyncio
async def test_users_undo_delete_data_and_revoke_with_encrypted_db(
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Verify /users decrypted rendering, Undo, /delete_data, and /revoke on encrypted DB."""
    settings = make_test_settings(
        tmp_path,
        telegram_bot_token="123456:TEST_TOKEN",
        database_path=tmp_path / "data" / "health_coach.db",
    )
    db = await make_db(tmp_path, admin_id=None, db_path=settings.database_path)
    await db.ensure_admin_user(100, username="admin_u", display_name="Admin User")
    raw_token, _ = await db.create_invite_token(created_by=100, label="Cousin Leo", ttl_days=7)
    status, _ = await db.redeem_invite_token(
        raw_token,
        telegram_user_id=200,
        username="leo_fit",
        display_name="Leo Silva",
        max_users=10,
    )
    assert status == "ok"

    users_upd = make_update(user_id=100, username="admin_u", first_name="Admin", last_name="User")
    await cmd_users(users_upd, make_context(settings=settings, db=db))
    rendered_users = users_upd.message.reply_html.call_args.args[0]
    assert "Leo Silva" in rendered_users and "@leo_fit" in rendered_users

    draft = await db.create_meal_draft(
        telegram_user_id=200,
        chat_id=200,
        granularity_mode="grouped",
        draft_json='{"items": []}',
        message_history_json="[]",
    )
    entry = await db.create_logged_entry(
        draft_id=draft.id,
        telegram_user_id=200,
        data_type="nutrition-log",
        resource_names=["users/me/dataTypes/nutrition/dataPoints/dp-undo"],
        summary_text="Banana 105 kcal",
    )
    await db.delete_meal_draft(draft.id)
    gh_mock = SimpleNamespace(
        for_user=lambda _uid, _lang="en": SimpleNamespace(batch_delete=AsyncMock())
    )
    undo_upd = make_callback_update(
        f"undo:{entry.id}", user_id=200, username="leo_fit", first_name="Leo", last_name="Silva"
    )
    await handle_callback_query(
        undo_upd, make_context(settings=settings, db=db, gh_client=gh_mock, i18n=i18n)
    )
    assert await db.get_logged_entry(entry.id) is None
    undo_upd.callback_query.edit_message_text.assert_awaited_once_with(
        text=i18n.msg("callbacks.undo_success")
    )

    await db.upsert_user_profile(100, goal="Admin personal goal")
    await db.save_coach_messages_json(100, '[{"role": "user", "text": "Admin secret"}]')
    await db.reset_user_personal_data(100)
    assert await db.get_user_profile(100) is None
    assert await db.get_coach_messages_json(100) is None
    admin_after = await db.get_user(100)
    assert admin_after is not None and admin_after.role == "admin"

    await cmd_revoke(
        make_update(user_id=100, username="admin_u", first_name="Admin", last_name="User"),
        make_context(
            args=["200"], bot=SimpleNamespace(), settings=settings, db=db, retry_queue=None
        ),
    )
    assert await db.get_user(200) is None


_V031_SCHEMA_SQL = """
CREATE TABLE users (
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
CREATE TABLE invite_tokens (
    token_hash TEXT PRIMARY KEY,
    created_by INTEGER NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL,
    used_by INTEGER,
    used_at TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (created_by) REFERENCES users(telegram_user_id) ON DELETE CASCADE
);
CREATE TABLE user_llm_config (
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
CREATE TABLE oauth_tokens (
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
CREATE TABLE oauth_states (
    state TEXT PRIMARY KEY,
    telegram_user_id INTEGER NOT NULL,
    expires_at TEXT NOT NULL,
    FOREIGN KEY (telegram_user_id) REFERENCES users(telegram_user_id) ON DELETE CASCADE
);
CREATE TABLE meal_drafts (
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
CREATE TABLE logged_entries (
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
CREATE TABLE user_profile (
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
CREATE TABLE coach_messages (
    telegram_user_id INTEGER PRIMARY KEY,
    messages_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    FOREIGN KEY (telegram_user_id) REFERENCES users(telegram_user_id) ON DELETE CASCADE
);
CREATE TABLE pending_announcements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_user_id INTEGER NOT NULL,
    message_text TEXT NOT NULL,
    deliver_after TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (telegram_user_id) REFERENCES users(telegram_user_id) ON DELETE CASCADE
);
"""


async def _create_v031_legacy_db(db_path: Path) -> None:
    fernet = Fernet(TEST_FERNET_KEY.encode("utf-8"))
    now = datetime.now(UTC)
    now_iso = now.isoformat()
    future_iso = (now + timedelta(minutes=30)).isoformat()

    def _enc(raw: bytes) -> str:
        return "fernet:" + fernet.encrypt(raw).decode("utf-8")

    async with aiosqlite.connect(db_path) as conn:
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA foreign_keys=ON;")
        await conn.executescript(_V031_SCHEMA_SQL)
        await conn.execute(
            "INSERT INTO users (telegram_user_id, role, username, display_name, created_at, updated_at) VALUES (?, 'admin', ?, ?, ?, ?)",
            (100, _enc(b"v031_user"), _enc(b"V031 User"), now_iso, now_iso),
        )
        await conn.execute(
            """
            INSERT INTO meal_drafts (
                id, telegram_user_id, chat_id, status, granularity_mode,
                draft_json, message_history_json, media_paths_json,
                created_at, updated_at, expires_at
            ) VALUES (?, ?, ?, 'active', 'grouped', ?, ?, ?, ?, ?, ?)
            """,
            (
                1,
                100,
                100,
                _enc(b'{"meal": "existing"}'),
                _enc(b"[]"),
                _enc(b'["data/media_cache/100/old.jpg"]'),
                now_iso,
                now_iso,
                future_iso,
            ),
        )
        await conn.commit()


@pytest.mark.asyncio
async def test_v031_database_with_legacy_media_paths_column_works(tmp_path: Path) -> None:
    """Pre-existing v0.3.1 SQLite DB with meal_drafts.media_paths_json keeps working cleanly."""
    db_path = tmp_path / "v031_legacy.db"
    await _create_v031_legacy_db(db_path)

    db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await db.init()

    existing = await db.get_meal_draft(1)
    assert existing is not None
    assert existing.draft_json == '{"meal": "existing"}'

    created = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="separated",
        draft_json='{"meal": "new"}',
        message_history_json="[]",
    )
    assert created.draft_json == '{"meal": "new"}'

    fetched = await db.get_meal_draft(created.id)
    assert fetched is not None
    assert fetched.granularity_mode == "separated"

    await db.update_meal_draft(created.id, granularity_mode="grouped", status="expired")
    updated = await db.get_meal_draft(created.id)
    assert updated is not None
    assert updated.granularity_mode == "grouped"
    assert updated.status == "expired"

    stats = await db.run_periodic_cleanup()
    assert stats.deleted_drafts >= 1
    assert await db.get_meal_draft(created.id) is None


@pytest.mark.asyncio
async def test_decrypt_fails_closed_on_unencrypted_value_without_leaking(tmp_path: Path) -> None:
    """_decrypt must raise RuntimeError on non-empty unencrypted values without leaking them."""
    db = Database(tmp_path / "fail_closed.db", encryption_key=TEST_FERNET_KEY)
    with pytest.raises(RuntimeError) as exc_info:
        db._decrypt("secret-plaintext-token")
    assert "secret-plaintext-token" not in str(exc_info.value)
