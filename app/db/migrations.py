"""Disposable one-off SQLite startup migrations tracked via ``PRAGMA user_version``.

RETIRE-AFTER: 0.6.0
Post-deploy cleanup checklist once production has started on >= 0.5.2 and version >= 0.6.0:
1. Remove ``app/db/migrations.py`` (or clear the v1 migration handler while keeping
   ``PRAGMA user_version >= 1`` recorded/reserved so future migrations start at >= 2).
2. Remove the disposable ``last_google_preset_migration`` hook from ``app/db/base.py``,
   ``app/main.py``, and ``app/telegram/alerts.py``.
3. Remove ``tests/test_llm_preset_migration.py``, the temporary startup-alert
   migration assertions in ``tests/test_telemetry_and_stats.py``, and the temporary
   retirement-warning import/helpers/tests in ``tests/test_architecture_guardrails.py``.
4. Update ``docs/ARCHITECTURE.md`` if ``app/db/migrations.py`` is deleted completely.
"""

import contextlib
import json
import logging
from dataclasses import dataclass

import aiosqlite

from app.db.models import iso, utc_now
from app.llm_types import PROVIDER_PRESETS, AllowedProvider

logger = logging.getLogger(__name__)

SCHEMA_USER_VERSION: int = 1
RETIRE_IN_VERSION: str = "0.6.0"

_LEGACY_GOOGLE_DEFAULT_MODEL = "gemini-3.8-flash"
_LEGACY_GOOGLE_FAST_MODEL = "gemini-3.5-flash-lite"
_LEGACY_GOOGLE_COACH_MODEL = "gemini-4-hydrogen"
_LEGACY_GOOGLE_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-4-hydrogen",
)


@dataclass(frozen=True, slots=True)
class GooglePresetMigrationResult:
    """Aggregate summary of the one-off v1 Google default preset migration."""

    executed: bool
    migrated: int
    custom_kept: int


def _parse_fallback_models(raw_json: str | None) -> tuple[str, ...] | None:
    """Safely parse a JSON list of model name strings, returning None on invalid input."""
    if raw_json is None:
        return None
    try:
        parsed = json.loads(raw_json)
    except RecursionError, TypeError, ValueError:
        return None
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        return None
    return tuple(parsed)


async def _read_user_version(conn: aiosqlite.Connection) -> int:
    cur = await conn.execute("PRAGMA user_version")
    row = await cur.fetchone()
    return int(row[0]) if row is not None else 0


async def migrate_google_default_preset_v1(
    conn: aiosqlite.Connection,
) -> GooglePresetMigrationResult:
    """Migrate unmodified legacy Google v0 default rows once and set ``PRAGMA user_version = 1``."""
    if await _read_user_version(conn) >= SCHEMA_USER_VERSION:
        return GooglePresetMigrationResult(executed=False, migrated=0, custom_kept=0)

    target = PROVIDER_PRESETS[AllowedProvider.GOOGLE]
    target_fallbacks_json = json.dumps(list(target.fallback_models))
    migrated = 0
    custom_kept = 0

    await conn.execute("BEGIN IMMEDIATE")
    try:
        if await _read_user_version(conn) >= SCHEMA_USER_VERSION:
            await conn.rollback()
            return GooglePresetMigrationResult(executed=False, migrated=0, custom_kept=0)

        cur = await conn.execute(
            """
            SELECT telegram_user_id, default_model, fast_model, coach_model, fallback_models_json
            FROM user_llm_config
            WHERE provider = ?
            """,
            (AllowedProvider.GOOGLE.value,),
        )
        rows = await cur.fetchall()
        now = iso(utc_now())

        for row in rows:
            fallbacks = _parse_fallback_models(
                str(row["fallback_models_json"])
                if row["fallback_models_json"] is not None
                else None
            )
            matches_v0_preset = (
                str(row["default_model"]) == _LEGACY_GOOGLE_DEFAULT_MODEL
                and str(row["fast_model"]) == _LEGACY_GOOGLE_FAST_MODEL
                and str(row["coach_model"]) == _LEGACY_GOOGLE_COACH_MODEL
                and fallbacks == _LEGACY_GOOGLE_FALLBACK_MODELS
            )
            if not matches_v0_preset:
                custom_kept += 1
                continue

            await conn.execute(
                """
                UPDATE user_llm_config
                SET default_model = ?,
                    fast_model = ?,
                    coach_model = ?,
                    fallback_models_json = ?,
                    updated_at = ?
                WHERE telegram_user_id = ?
                """,
                (
                    target.default_model,
                    target.fast_model,
                    target.coach_model,
                    target_fallbacks_json,
                    now,
                    int(row["telegram_user_id"]),
                ),
            )
            migrated += 1

        # SQLite does not accept bound parameters in PRAGMA statements.
        await conn.execute(f"PRAGMA user_version = {SCHEMA_USER_VERSION}")
        await conn.commit()
    except BaseException:
        with contextlib.suppress(aiosqlite.Error):
            await conn.rollback()
        raise

    logger.info(
        "Applied SQLite user_version=%d Google LLM preset migration (migrated=%d, custom_kept=%d)",
        SCHEMA_USER_VERSION,
        migrated,
        custom_kept,
    )
    return GooglePresetMigrationResult(
        executed=True,
        migrated=migrated,
        custom_kept=custom_kept,
    )
