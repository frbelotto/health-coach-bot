"""Database connection lifecycle, health check, and shared row hydrators."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from app.db.crypto import FernetCryptoMixin
from app.db.models import (
    SQLITE_BUSY_TIMEOUT_MS,
    InviteTokenRecord,
    LoggedEntryRecord,
    MealDraftRecord,
    OAuthTokenRecord,
    UserProfileRecord,
    UserRecord,
    _parse_iso,
    _utc_now,
)
from app.db.schema import init_schema_and_migrate
from app.fs_utils import restrict_path_permissions

logger = logging.getLogger(__name__)


class DatabaseBase(FernetCryptoMixin):
    """Core async SQLite lifecycle, encryption setup, and row hydration helpers."""

    def __init__(self, db_path: Path, encryption_key: str) -> None:
        self.db_path = db_path
        self._init_fernet(encryption_key)
        self._invite_lock = asyncio.Lock()

    def _restrict_db_files(self) -> None:
        restrict_path_permissions(self.db_path.parent, 0o700)
        for suffix in ("", "-wal", "-shm"):
            restrict_path_permissions(Path(f"{self.db_path}{suffix}"), 0o600)

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        async with aiosqlite.connect(self.db_path, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS};")
            await conn.execute("PRAGMA foreign_keys=ON;")
            await conn.execute("PRAGMA secure_delete = ON;")
            yield conn

    async def check_health(self) -> bool:
        """Verify SQLite connectivity with a lightweight read query."""
        try:
            async with self._connect() as conn:
                cur = await conn.execute("SELECT 1")
                row = await cur.fetchone()
                return row is not None
        except aiosqlite.Error:
            logger.exception("SQLite health check failed")
            return False

    async def init(self) -> None:
        """Create schema, apply migrations, enforce WAL, and tighten DB file permissions."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        restrict_path_permissions(self.db_path.parent, 0o700)
        async with self._connect() as conn:
            await init_schema_and_migrate(conn, encrypt=self._encrypt, decrypt=self._decrypt)
        self._restrict_db_files()

    async def _collect_user_media_paths(
        self,
        conn: aiosqlite.Connection,
        telegram_user_id: int,
    ) -> list[str]:
        """Collect all residual legacy media paths from a user's meal_drafts rows."""
        cur_media = await conn.execute(
            "SELECT media_paths_json FROM meal_drafts WHERE telegram_user_id = ?",
            (telegram_user_id,),
        )
        paths: list[str] = []
        for row in await cur_media.fetchall():
            paths.extend(self._decrypt_json_list(row["media_paths_json"]))
        return paths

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
            last_announced_at=_parse_iso(
                str(row["last_announced_at"]) if row["last_announced_at"] else None
            ),
            coach_persona=str(row["coach_persona"] or "gentle_nutritionist"),
            coach_custom_prompt=self._decrypt_optional(row["coach_custom_prompt"]),
            coach_history_feedback_enabled=bool(row["coach_history_feedback_enabled"]),
            coach_life_impact_enabled=bool(row["coach_life_impact_enabled"]),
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

    def _row_to_oauth_record(self, row: aiosqlite.Row, *, prefix: str = "") -> OAuthTokenRecord:
        return OAuthTokenRecord(
            telegram_user_id=int(row[f"{prefix}telegram_user_id"]),
            access_token=self._decrypt(str(row[f"{prefix}access_token"])),
            refresh_token=self._decrypt(str(row[f"{prefix}refresh_token"])),
            expires_at=_parse_iso(str(row[f"{prefix}expires_at"])) or _utc_now(),
            refresh_issued_at=_parse_iso(str(row[f"{prefix}refresh_issued_at"])) or _utc_now(),
            scope=str(row[f"{prefix}scope"]),
            expiry_alert_sent=bool(row[f"{prefix}expiry_alert_sent"]),
        )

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

    def _row_to_logged_entry(self, row: aiosqlite.Row) -> LoggedEntryRecord:
        return LoggedEntryRecord(
            id=int(row["id"]),
            draft_id=int(row["draft_id"]) if row["draft_id"] is not None else None,
            telegram_user_id=int(row["telegram_user_id"]),
            data_type=str(row["data_type"]),
            resource_names=self._decrypt_json_list(row["resource_names_json"]),
            summary_text=self._decrypt(str(row["summary_text"] or "")),
            created_at=_parse_iso(str(row["created_at"])) or _utc_now(),
            coach_tip=self._decrypt(str(row["coach_tip"] or "")),
            meal_type=str(row["meal_type"] or ""),
        )

    def _row_to_user_profile(self, row: aiosqlite.Row) -> UserProfileRecord:
        return UserProfileRecord(
            telegram_user_id=int(row["telegram_user_id"]),
            goal=self._decrypt(str(row["goal"] or "")),
            dietary_preferences=self._decrypt(str(row["dietary_preferences"] or "")),
            restrictions=self._decrypt(str(row["restrictions"] or "")),
            notes=self._decrypt(str(row["notes"] or "")),
            updated_at=_parse_iso(str(row["updated_at"])) or _utc_now(),
            routine_and_training=self._decrypt(str(row["routine_and_training"] or "")),
            active_plan=self._decrypt(str(row["active_plan"] or "")),
        )
