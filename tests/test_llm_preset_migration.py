"""Tests for disposable v1 one-off Google LLM default preset migration.

RETIRE-AFTER: 0.6.0 — delete this file together with app/db/migrations.py.
"""

import importlib.util
import json
import logging
import sqlite3
import sys
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.db import Database
from app.db.migrations import GooglePresetMigrationResult
from app.llm_types import PROVIDER_PRESETS, AllowedProvider, UserLLMConfig
from tests.conftest import TEST_FERNET_KEY

REPO_ROOT = Path(__file__).resolve().parent.parent
SANITIZE_SCRIPT_PATH = REPO_ROOT / "scripts" / "sanitize_staging_db.py"

LEGACY_GOOGLE_FALLBACKS = [
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-4-hydrogen",
]


def _load_sanitizer_module() -> Any:
    """Dynamically load scripts/sanitize_staging_db.py without requiring packaging."""
    module_name = "sanitize_staging_db"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, SANITIZE_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _legacy_google_config(
    api_key: str = "AIzaLegacyUserKey1234567890",
    *,
    default_model: str = "gemini-3.8-flash",
    fast_model: str = "gemini-3.5-flash-lite",
    coach_model: str = "gemini-4-hydrogen",
    fallback_models: list[str] | None = None,
) -> UserLLMConfig:
    return UserLLMConfig(
        provider=AllowedProvider.GOOGLE,
        api_key=SecretStr(api_key),
        default_model=default_model,
        fast_model=fast_model,
        coach_model=coach_model,
        fallback_models=list(
            LEGACY_GOOGLE_FALLBACKS if fallback_models is None else fallback_models
        ),
    )


async def _add_user(db: Database, user_id: int) -> None:
    if user_id == 100:
        await db.ensure_admin_user(user_id, username="admin_user", display_name="Admin")
        return
    token, _ = await db.create_invite_token(created_by=100, label=f"user-{user_id}")
    status, _ = await db.redeem_invite_token(
        token,
        telegram_user_id=user_id,
        username=f"user_{user_id}",
        display_name=f"User {user_id}",
        max_users=50,
    )
    assert status == "ok"


async def _get_user_version(db_path: Path) -> int:
    async with aiosqlite.connect(db_path) as conn:
        row = await (await conn.execute("PRAGMA user_version")).fetchone()
    assert row is not None
    return int(row[0])


async def _set_user_version(db_path: Path, version: int) -> None:
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute(f"PRAGMA user_version = {version}")
        await conn.commit()


async def _seed_pre_v1_db(db_path: Path) -> Database:
    db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await _add_user(db, 100)
    await _set_user_version(db_path, 0)
    return db


@pytest.mark.asyncio
async def test_migrates_unmodified_google_v0_user_and_bumps_user_version(tmp_path: Path) -> None:
    db_path = tmp_path / "bot.db"
    seed_db = await _seed_pre_v1_db(db_path)
    secret_key = "AIzaLegacyUserKey1234567890"
    await seed_db.save_user_llm_config(100, _legacy_google_config(secret_key))
    await _set_user_version(db_path, 0)

    migrated_db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await migrated_db.init()

    assert await _get_user_version(db_path) == 1
    assert migrated_db.last_google_preset_migration == GooglePresetMigrationResult(
        executed=True,
        migrated=1,
        custom_kept=0,
    )
    cfg = await migrated_db.get_user_llm_config(100)
    preset = PROVIDER_PRESETS[AllowedProvider.GOOGLE]
    assert cfg is not None
    assert cfg.provider == AllowedProvider.GOOGLE
    assert cfg.api_key.get_secret_value() == secret_key
    assert cfg.default_model == preset.default_model
    assert cfg.fast_model == preset.fast_model
    assert cfg.coach_model == preset.coach_model
    assert cfg.fallback_models == list(preset.fallback_models)


@pytest.mark.asyncio
async def test_migrates_equivalent_fallback_json_with_whitespace_formatting(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "bot.db"
    seed_db = await _seed_pre_v1_db(db_path)
    await seed_db.save_user_llm_config(100, _legacy_google_config())
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute(
            "UPDATE user_llm_config SET fallback_models_json = ? WHERE telegram_user_id = 100",
            ('[  "gemini-3.8-flash" , "gemini-3.5-flash-lite" ,  "gemini-4-hydrogen" ]',),
        )
        await conn.commit()
    await _set_user_version(db_path, 0)

    migrated_db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await migrated_db.init()

    assert migrated_db.last_google_preset_migration == GooglePresetMigrationResult(
        executed=True,
        migrated=1,
        custom_kept=0,
    )
    cfg = await migrated_db.get_user_llm_config(100)
    assert cfg is not None
    assert cfg.default_model == "gemini-helium"
    assert cfg.fallback_models == list(PROVIDER_PRESETS[AllowedProvider.GOOGLE].fallback_models)


@pytest.mark.asyncio
async def test_preserves_customized_google_and_non_google_configs(tmp_path: Path) -> None:
    db_path = tmp_path / "bot.db"
    seed_db = await _seed_pre_v1_db(db_path)
    custom_configs = {
        100: _legacy_google_config(default_model="gemini-2.5-pro"),
        201: _legacy_google_config(fast_model="gemini-2.5-flash-lite"),
        202: _legacy_google_config(coach_model="gemini-2.5-pro"),
        203: _legacy_google_config(
            fallback_models=["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"]
        ),
        204: UserLLMConfig.from_preset(AllowedProvider.OPENAI, "sk-openai-custom-1234567890"),
    }
    for uid, cfg in custom_configs.items():
        if uid != 100:
            await _add_user(seed_db, uid)
        await seed_db.save_user_llm_config(uid, cfg)
    await _add_user(seed_db, 205)
    await seed_db.save_user_llm_config(205, _legacy_google_config("AIzaUnmodifiedUser205Key"))
    await _set_user_version(db_path, 0)

    migrated_db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await migrated_db.init()

    assert await _get_user_version(db_path) == 1
    assert migrated_db.last_google_preset_migration == GooglePresetMigrationResult(
        executed=True,
        migrated=1,
        custom_kept=4,
    )
    for uid, original in custom_configs.items():
        loaded = await migrated_db.get_user_llm_config(uid)
        assert loaded == original

    migrated_205 = await migrated_db.get_user_llm_config(205)
    assert migrated_205 is not None
    assert migrated_205.default_model == "gemini-helium"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_fallbacks",
    [
        "",
        "{not valid json",
        '{"a": 1}',
        "[123]",
        '["gemini-3.8-flash", 123]',
        "[" * 1200 + "]" * 1200,
    ],
)
async def test_malformed_or_non_list_fallback_json_is_skipped_and_counted_as_custom(
    tmp_path: Path,
    raw_fallbacks: str,
) -> None:
    db_path = tmp_path / "bot.db"
    seed_db = await _seed_pre_v1_db(db_path)
    await seed_db.save_user_llm_config(100, _legacy_google_config())
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute(
            "UPDATE user_llm_config SET fallback_models_json = ? WHERE telegram_user_id = 100",
            (raw_fallbacks,),
        )
        await conn.commit()
    await _set_user_version(db_path, 0)

    migrated_db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await migrated_db.init()

    assert await _get_user_version(db_path) == 1
    assert migrated_db.last_google_preset_migration == GooglePresetMigrationResult(
        executed=True,
        migrated=0,
        custom_kept=1,
    )
    async with aiosqlite.connect(db_path) as conn:
        row = await (
            await conn.execute(
                "SELECT default_model, fallback_models_json FROM user_llm_config WHERE telegram_user_id = 100"
            )
        ).fetchone()
    assert row is not None
    assert row[0] == "gemini-3.8-flash"
    assert row[1] == raw_fallbacks


@pytest.mark.asyncio
async def test_second_init_is_noop_and_preserves_manual_revert(tmp_path: Path) -> None:
    db_path = tmp_path / "bot.db"
    seed_db = await _seed_pre_v1_db(db_path)
    await seed_db.save_user_llm_config(100, _legacy_google_config())
    await _set_user_version(db_path, 0)

    first_db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await first_db.init()
    assert await _get_user_version(db_path) == 1

    reverted = _legacy_google_config("AIzaManualRevertKey123456")
    await first_db.save_user_llm_config(100, reverted)

    second_db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await second_db.init()

    assert second_db.last_google_preset_migration == GooglePresetMigrationResult(
        executed=False,
        migrated=0,
        custom_kept=0,
    )
    loaded = await second_db.get_user_llm_config(100)
    assert loaded == reverted


@pytest.mark.asyncio
async def test_wrong_encryption_key_fails_closed_before_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "bot.db"
    seed_db = await _seed_pre_v1_db(db_path)
    await seed_db.save_user_llm_config(100, _legacy_google_config())
    await _set_user_version(db_path, 0)

    wrong_key = Fernet.generate_key().decode("utf-8")
    wrong_db = Database(db_path, encryption_key=wrong_key)
    with pytest.raises(RuntimeError, match="Failed to decrypt"):
        await wrong_db.init()

    assert wrong_db.last_google_preset_migration is None
    assert await _get_user_version(db_path) == 0
    loaded = await seed_db.get_user_llm_config(100)
    assert loaded is not None
    assert loaded.default_model == "gemini-3.8-flash"
    assert loaded.fallback_models == LEGACY_GOOGLE_FALLBACKS


@pytest.mark.asyncio
async def test_migration_logs_aggregate_counts_without_pii(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "bot.db"
    seed_db = await _seed_pre_v1_db(db_path)
    secret_uid = 987654321
    secret_key = "AIzaSuperSecretMigrationKey9999"
    await _add_user(seed_db, secret_uid)
    await seed_db.save_user_llm_config(secret_uid, _legacy_google_config(secret_key))
    await seed_db.save_user_llm_config(100, _legacy_google_config(default_model="gemini-2.5-pro"))
    await _set_user_version(db_path, 0)

    with caplog.at_level(logging.INFO, logger="app.db.migrations"):
        migrated_db = Database(db_path, encryption_key=TEST_FERNET_KEY)
        await migrated_db.init()

    combined = "\n".join(record.getMessage() for record in caplog.records)
    assert "migrated=1" in combined
    assert "custom_kept=1" in combined
    assert str(secret_uid) not in combined
    assert secret_key not in combined


@pytest.mark.asyncio
async def test_sanitize_staging_database_preserves_user_version_across_vacuum(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "bot.db"
    seed_db = await _seed_pre_v1_db(db_path)
    await seed_db.save_user_llm_config(100, _legacy_google_config())
    await _set_user_version(db_path, 0)

    migrated_db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await migrated_db.init()
    assert await _get_user_version(db_path) == 1

    sanitizer = _load_sanitizer_module()
    sanitizer.sanitize_staging_database(db_path, admin_telegram_user_id=100)

    with sqlite3.connect(db_path) as conn:
        row = conn.execute("PRAGMA user_version").fetchone()
    assert row is not None and int(row[0]) == 1

    reopened = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await reopened.init()
    assert reopened.last_google_preset_migration == GooglePresetMigrationResult(
        executed=False,
        migrated=0,
        custom_kept=0,
    )
    loaded = await reopened.get_user_llm_config(100)
    assert loaded is not None
    assert loaded.default_model == "gemini-helium"
    assert json.dumps(loaded.fallback_models) == json.dumps(
        list(PROVIDER_PRESETS[AllowedProvider.GOOGLE].fallback_models)
    )


@pytest.mark.asyncio
async def test_empty_database_sets_user_version_with_zero_counts(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.db"
    db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await db.init()

    assert await _get_user_version(db_path) == 1
    assert db.last_google_preset_migration == GooglePresetMigrationResult(
        executed=True,
        migrated=0,
        custom_kept=0,
    )


@pytest.mark.asyncio
async def test_mid_migration_error_rolls_back_rows_and_user_version(tmp_path: Path) -> None:
    db_path = tmp_path / "rollback.db"
    seed_db = await _seed_pre_v1_db(db_path)
    await seed_db.save_user_llm_config(100, _legacy_google_config("AIzaUser100LegacyKey"))
    await _add_user(seed_db, 201)
    await seed_db.save_user_llm_config(201, _legacy_google_config("AIzaUser201LegacyKey"))
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute(
            """
            CREATE TRIGGER fail_on_user_201
            BEFORE UPDATE ON user_llm_config
            WHEN NEW.telegram_user_id = 201
            BEGIN
                SELECT RAISE(ABORT, 'simulated migration error');
            END;
            """
        )
        await conn.commit()
    await _set_user_version(db_path, 0)

    failing_db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    with pytest.raises(aiosqlite.IntegrityError, match="simulated migration error"):
        await failing_db.init()

    assert failing_db.last_google_preset_migration is None
    assert await _get_user_version(db_path) == 0

    async with aiosqlite.connect(db_path) as conn:
        await conn.execute("DROP TRIGGER fail_on_user_201")
        rows = await (
            await conn.execute(
                "SELECT telegram_user_id, default_model FROM user_llm_config ORDER BY telegram_user_id"
            )
        ).fetchall()
    assert [(int(r[0]), str(r[1])) for r in rows] == [
        (100, "gemini-3.8-flash"),
        (201, "gemini-3.8-flash"),
    ]
