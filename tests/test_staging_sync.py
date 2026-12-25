from __future__ import annotations

import contextlib
import importlib.util
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.db import Database
from app.llm_types import AllowedProvider, UserLLMConfig
from tests.conftest import TEST_FERNET_KEY, TEST_LLM_CONFIG

REPO_ROOT = Path(__file__).resolve().parent.parent
SANITIZE_SCRIPT_PATH = REPO_ROOT / "scripts" / "sanitize_staging_db.py"
SYNC_SCRIPT_PATH = REPO_ROOT / "scripts" / "sync_staging_db.sh"

_PURGE_TABLES: tuple[str, ...] = (
    "pending_announcements",
    "invite_tokens",
    "oauth_states",
    "meal_drafts",
    "logged_entries",
    "coach_messages",
    "telemetry_events",
)


def _load_sanitizer_module() -> Any:
    """Dynamically load scripts/sanitize_staging_db.py without requiring packaging."""
    module_name = "sanitize_staging_db"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, SANITIZE_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Register before exec_module so frozen/slots dataclasses resolve postponed annotations.
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


async def _seed_prod_like_database(db_path: Path) -> tuple[int, int, list[str]]:
    db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await db.init()

    admin_id, member_id = 100, 200
    member_llm = UserLLMConfig.from_preset(
        AllowedProvider.OPENAI, "sk-test-member-secret-key-0987654321"
    )
    await db.ensure_admin_user(admin_id, username="admin_user", display_name="Admin User")
    await db.update_user_weekly_summary(admin_id, enabled=True, day_of_week=6, hour=19, minute=30)
    await db.save_user_llm_config(admin_id, TEST_LLM_CONFIG)
    await db.save_oauth_tokens(
        admin_id,
        access_token="admin-access-token",
        refresh_token="admin-refresh-token",
        expires_in_seconds=3600,
        scope="https://www.googleapis.com/auth/googlehealth.nutrition.readonly",
    )
    await db.upsert_user_profile(
        admin_id,
        goal="Lean bulk",
        dietary_preferences="High protein",
        restrictions="No shellfish",
        notes="Admin note",
        routine_and_training="Strength 4x/week",
        active_plan="2400 kcal/day",
    )

    invite_token, _ = await db.create_invite_token(created_by=admin_id, label="Beta Tester")
    status, _ = await db.redeem_invite_token(
        invite_token,
        telegram_user_id=member_id,
        username="secret_member_user",
        display_name="Secret Member Name",
        max_users=5,
    )
    assert status == "ok"

    await db.update_user_weekly_summary(member_id, enabled=True, day_of_week=0, hour=9, minute=0)
    await db.save_user_llm_config(member_id, member_llm)
    await db.save_oauth_tokens(
        member_id,
        access_token="member-access-token",
        refresh_token="member-refresh-token",
        expires_in_seconds=3600,
        scope="https://www.googleapis.com/auth/googlehealth.nutrition.readonly",
    )
    await db.upsert_user_profile(
        member_id,
        goal="Member secret goal",
        dietary_preferences="Vegan",
        restrictions="Peanut allergy",
        notes="Member note",
    )

    deliver_after = datetime.now(UTC) + timedelta(hours=4)
    for uid, label in ((admin_id, "admin"), (member_id, "member")):
        await db.save_oauth_state(f"state-{label}-123456", uid)
        await db.enqueue_pending_announcement(
            telegram_user_id=uid,
            message_text=f"Announcement for {label}",
            deliver_after=deliver_after,
        )
        draft = await db.create_meal_draft(
            telegram_user_id=uid,
            chat_id=uid,
            granularity_mode="grouped",
            draft_json=f'{{"title": "{label} meal"}}',
            message_history_json=f'["{label} history"]',
        )
        await db.create_logged_entry(
            draft_id=draft.id,
            telegram_user_id=uid,
            data_type="nutrition",
            resource_names=[f"users/me/dataTypes/nutrition/dataPoints/{label}-1"],
            summary_text=f"{label} salmon bowl",
            coach_tip=f"{label} coach tip",
            meal_type="lunch",
        )
        await db.save_coach_messages_json(uid, f'[{{"role": "user", "content": "{label} chat"}}]')
        await db.record_telemetry_event(
            telegram_user_id=uid,
            event_type="cmd_today",
            status="ok",
            latency_ms=42,
        )

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        member_ciphertexts = [
            str(
                conn.execute(
                    f"SELECT {col} FROM {tbl} WHERE telegram_user_id = ?", (member_id,)
                ).fetchone()[0]
            )
            for tbl, col in (
                ("users", "username"),
                ("oauth_tokens", "refresh_token"),
                ("user_llm_config", "api_key_encrypted"),
                ("user_profile", "goal"),
            )
        ]
    assert all(token.startswith("fernet:") for token in member_ciphertexts)
    return admin_id, member_id, member_ciphertexts


@pytest.mark.asyncio
async def test_sanitize_staging_database_keeps_only_admin_settings(tmp_path: Path) -> None:
    """Sanitization retains only the admin account/settings and deletes non-admin records."""
    sanitizer = _load_sanitizer_module()
    db_path = tmp_path / "health_coach.db"
    admin_id, member_id, _ciphertexts = await _seed_prod_like_database(db_path)

    result = sanitizer.sanitize_staging_database(db_path, admin_telegram_user_id=admin_id)
    assert result.deleted_users == 1

    reopened = Database(db_path, encryption_key=TEST_FERNET_KEY)
    users = await reopened.list_users()
    assert [u.telegram_user_id for u in users] == [admin_id]
    assert users[0].weekly_summary_enabled is False
    assert users[0].username == "admin_user"

    admin_llm = await reopened.get_user_llm_config(admin_id)
    assert admin_llm is not None
    assert admin_llm.api_key.get_secret_value() == TEST_LLM_CONFIG.api_key.get_secret_value()
    admin_oauth = await reopened.get_oauth_tokens(admin_id)
    assert admin_oauth is not None and admin_oauth.refresh_token == "admin-refresh-token"
    admin_profile = await reopened.get_user_profile(admin_id)
    assert admin_profile is not None and admin_profile.goal == "Lean bulk"

    assert await reopened.get_user(member_id) is None
    assert await reopened.get_user_llm_config(member_id) is None
    assert await reopened.get_oauth_tokens(member_id) is None


@pytest.mark.asyncio
async def test_sanitize_staging_database_purges_volatile_tables_and_scrubs_ciphertexts(
    tmp_path: Path,
) -> None:
    """Sanitization empties all volatile tables and VACUUM-scrubs deleted Fernet ciphertexts."""
    sanitizer = _load_sanitizer_module()
    db_path = tmp_path / "health_coach.db"
    admin_id, _member_id, member_ciphertexts = await _seed_prod_like_database(db_path)

    result = sanitizer.sanitize_staging_database(db_path, admin_telegram_user_id=admin_id)
    for table in _PURGE_TABLES:
        assert result.purged_rows[table] >= 1

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
        for table in _PURGE_TABLES:
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0

    raw_bytes = db_path.read_bytes()
    for ciphertext in member_ciphertexts:
        assert ciphertext.encode("utf-8") not in raw_bytes


def test_sanitize_staging_database_rejects_invalid_inputs_and_missing_admin(
    tmp_path: Path,
) -> None:
    """Sanitizer fails fast for invalid admin IDs, missing files, or absent admin rows."""
    sanitizer = _load_sanitizer_module()
    missing_db = tmp_path / "does_not_exist.db"

    with pytest.raises(ValueError, match="positive integer"):
        sanitizer.sanitize_staging_database(missing_db, admin_telegram_user_id=0)

    with pytest.raises(ValueError, match="positive integer"):
        sanitizer.sanitize_staging_database(missing_db, admin_telegram_user_id=-5)

    with pytest.raises(FileNotFoundError):
        sanitizer.sanitize_staging_database(missing_db, admin_telegram_user_id=100)

    db_path = tmp_path / "no_admin.db"
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "CREATE TABLE users (telegram_user_id INTEGER PRIMARY KEY, weekly_summary_enabled INTEGER NOT NULL DEFAULT 0)"
        )
        conn.execute("INSERT INTO users VALUES (200, 1)")
        conn.commit()

    with pytest.raises(LookupError, match="100"):
        sanitizer.sanitize_staging_database(db_path, admin_telegram_user_id=100)


@pytest.mark.parametrize("extra_args", [[], ["--reset"]])
def test_sync_script_rejects_identical_prod_and_staging_volumes(extra_args: list[str]) -> None:
    """sync_staging_db.sh aborts immediately when PROD_VOLUME equals STAGING_VOLUME."""
    env = os.environ.copy()
    env.update(
        {
            "PROD_VOLUME": "shared-health-coach-data",
            "STAGING_VOLUME": "shared-health-coach-data",
            "ADMIN_TELEGRAM_USER_ID": "100",
        }
    )
    proc = subprocess.run(
        ["bash", str(SYNC_SCRIPT_PATH), *extra_args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "must not be the same volume" in proc.stderr


def test_sync_script_rejects_invalid_admin_id_without_leaking_env_secrets(
    tmp_path: Path,
) -> None:
    """Invalid ADMIN_TELEGRAM_USER_ID fails cleanly without printing other .env.staging secrets."""
    secret_sentinel = "super-secret-fernet-sentinel-value"
    env_file = tmp_path / ".env.staging"
    env_file.write_text(
        f"TOKEN_ENCRYPTION_KEY={secret_sentinel}\nADMIN_TELEGRAM_USER_ID=not-a-number\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env.pop("ADMIN_TELEGRAM_USER_ID", None)
    env["STAGING_ENV_FILE"] = str(env_file)

    proc = subprocess.run(
        ["bash", str(SYNC_SCRIPT_PATH)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "ADMIN_TELEGRAM_USER_ID" in proc.stderr
    assert secret_sentinel not in proc.stdout
    assert secret_sentinel not in proc.stderr


def test_staging_config_and_ignore_hygiene() -> None:
    """Staging Compose, env template, and ignore files enforce strict production isolation."""
    gitignore_lines = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env.*" in gitignore_lines
    assert "!.env.staging.example" in gitignore_lines
    assert "!.env.staging" not in gitignore_lines

    dockerignore_lines = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert ".env.*" in dockerignore_lines
    assert "scripts/" in dockerignore_lines

    env_example = (REPO_ROOT / ".env.staging.example").read_text(encoding="utf-8")
    assert "/staging/oauth/callback" in env_example
    assert "MAX_USERS=5" in env_example
    assert "OAUTH_TESTING_EXPIRY_ALERT=false" in env_example
    assert "replace-with-" in env_example

    staging_compose = (REPO_ROOT / "docker-compose.staging.yml").read_text(encoding="utf-8")
    assert "name: health-coach-staging" in staging_compose
    assert "container_name: health-coach-bot-staging" in staging_compose
    assert "env_file: !override" in staging_compose
    assert ".env.staging" in staging_compose
    assert "ports: !override" in staging_compose
    assert '"127.0.0.1:8081:8080"' in staging_compose

    prod_compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "container_name: health-coach-bot" in prod_compose
    assert '"127.0.0.1:8080:8080"' in prod_compose


def test_sanitize_staging_database_fails_closed_on_unknown_table(tmp_path: Path) -> None:
    """Sanitizer refuses snapshots containing unallowlisted tables to prevent silent PII leaks."""
    sanitizer = _load_sanitizer_module()
    db_path = tmp_path / "unknown_table.db"
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "CREATE TABLE users (telegram_user_id INTEGER PRIMARY KEY, weekly_summary_enabled INTEGER NOT NULL DEFAULT 0)"
        )
        conn.execute("INSERT INTO users VALUES (100, 0)")
        conn.execute("CREATE TABLE future_sensitive_table (telegram_user_id INTEGER, secret TEXT)")
        conn.execute("INSERT INTO future_sensitive_table VALUES (200, 'leak')")
        conn.commit()

    with pytest.raises(RuntimeError, match="future_sensitive_table"):
        sanitizer.sanitize_staging_database(db_path, admin_telegram_user_id=100)


@pytest.mark.asyncio
async def test_sanitize_staging_database_scrubs_orphan_rows_in_retained_tables(
    tmp_path: Path,
) -> None:
    """Orphan non-admin rows in retained tables are explicitly deleted even without CASCADE."""
    sanitizer = _load_sanitizer_module()
    db_path = tmp_path / "orphans.db"
    db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.execute(
            """
            INSERT INTO user_llm_config (
                telegram_user_id, provider, api_key_encrypted,
                default_model, fast_model, coach_model, fallback_models_json, updated_at
            ) VALUES (999, 'openai', 'fernet:orphan-key', 'gpt-4o', 'gpt-4o-mini', 'gpt-4o', '[]', '2026-01-01T00:00:00+00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO oauth_tokens (
                telegram_user_id, access_token, refresh_token,
                expires_at, refresh_issued_at, scope, expiry_alert_sent, updated_at
            ) VALUES (999, 'fernet:a', 'fernet:r', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', 'scope', 0, '2026-01-01T00:00:00+00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO user_profile (
                telegram_user_id, goal, dietary_preferences, restrictions, notes, updated_at
            ) VALUES (999, 'fernet:g', 'fernet:p', 'fernet:r', 'fernet:n', '2026-01-01T00:00:00+00:00')
            """
        )
        conn.commit()

    sanitizer.sanitize_staging_database(db_path, admin_telegram_user_id=100)
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        for table in ("user_llm_config", "oauth_tokens", "user_profile"):
            remaining = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE telegram_user_id != 100"
            ).fetchone()[0]
            assert remaining == 0


def test_sync_script_rejects_identical_prod_and_staging_containers() -> None:
    """sync_staging_db.sh aborts immediately when PROD_CONTAINER equals STAGING_CONTAINER."""
    env = os.environ.copy()
    env.update(
        {
            "PROD_CONTAINER": "health-coach-bot",
            "STAGING_CONTAINER": "health-coach-bot",
            "ADMIN_TELEGRAM_USER_ID": "100",
        }
    )
    proc = subprocess.run(
        ["bash", str(SYNC_SCRIPT_PATH), "--reset"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "must not be the same container" in proc.stderr


def test_sync_script_uses_immutable_image_id_umask_and_rootless_support() -> None:
    """sync_staging_db.sh uses {{.Image}}, umask 077 during install, and rootless detection."""
    script_text = SYNC_SCRIPT_PATH.read_text(encoding="utf-8")
    assert "{{.Config.Image}}" not in script_text
    assert "{{.Image}}" in script_text
    assert "assert_safe_staging_volume_project" in script_text
    assert "rootless" in script_text
    install_section = script_text.split("Installing sanitized snapshot", maxsplit=1)[1]
    assert "os.umask(0o077)" in install_section
    assert install_section.index("os.chmod(data_dir, 0o700)") < install_section.index(
        'tmp_db.open("wb")'
    )


def test_staging_docs_warn_about_shared_oauth_revocation_and_ci_pins_setup_uv() -> None:
    """Staging template/docs warn about RFC 7009 cross-revocation and CI pins setup-uv."""
    env_example = (REPO_ROOT / ".env.staging.example").read_text(encoding="utf-8")
    assert "RFC 7009" in env_example
    staging_guide = (REPO_ROOT / "docs" / "STAGING_GUIDE.md").read_text(encoding="utf-8")
    assert "RFC 7009" in staging_guide
    assert "cp .env.staging ../health-coach-bot-staging/.env.staging" not in staging_guide
    assert "health-coach-staging-deploy.timer" in staging_guide
    setup_guide = (REPO_ROOT / "docs" / "SETUP_GUIDE.md").read_text(encoding="utf-8")
    assert "STAGING_GUIDE.md" in setup_guide

    ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "astral-sh/setup-uv@v10.4.2" in ci_yml
    assert "ruff check app tests scripts" in ci_yml
    assert "ruff format --check app tests scripts" in ci_yml
