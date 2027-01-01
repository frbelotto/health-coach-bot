"""Meal drafts, undoable logged entries, coach tips, and periodic cleanup."""

import json
from datetime import datetime, timedelta
from typing import Any

import aiosqlite

from app.db.base import DatabaseBase
from app.db.models import (
    INVITE_TOKEN_PURGE_DAYS,
    CleanupStats,
    LoggedEntryRecord,
    MealDraftRecord,
    RecentCoachTip,
    iso,
    parse_iso,
    utc_now,
)


class MealsMixin(DatabaseBase):
    """Meal draft lifecycle, logged entry undo records, and retention cleanup."""

    async def create_meal_draft(
        self,
        *,
        telegram_user_id: int,
        chat_id: int,
        granularity_mode: str,
        draft_json: str,
        message_history_json: str | None,
        ttl_minutes: int = 1440,
        expire_previous: bool = False,
    ) -> MealDraftRecord:
        now = utc_now()
        expires_at = now + timedelta(minutes=ttl_minutes)
        async with self._connect() as conn:
            if expire_previous:
                await conn.execute(
                    """
                    UPDATE meal_drafts
                    SET status = 'expired', updated_at = ?
                    WHERE telegram_user_id = ? AND status = 'active'
                    """,
                    (iso(now), telegram_user_id),
                )
            cur = await conn.execute(
                """
                INSERT INTO meal_drafts (
                    telegram_user_id, chat_id, status, granularity_mode,
                    draft_json, message_history_json,
                    created_at, updated_at, expires_at
                ) VALUES (?, ?, 'active', ?, ?, ?, ?, ?, ?)
                """,
                (
                    telegram_user_id,
                    chat_id,
                    granularity_mode,
                    self._encrypt(draft_json),
                    self._encrypt_optional(message_history_json),
                    iso(now),
                    iso(now),
                    iso(expires_at),
                ),
            )
            draft_id = int(cur.lastrowid)
            row_cur = await conn.execute("SELECT * FROM meal_drafts WHERE id = ?", (draft_id,))
            row = await row_cur.fetchone()
            await conn.commit()
        if row is None:
            raise LookupError(f"Meal draft {draft_id} could not be loaded after insert.")
        return self._row_to_draft(row)

    async def get_meal_draft(self, draft_id: int) -> MealDraftRecord | None:
        async with self._connect() as conn:
            cur = await conn.execute("SELECT * FROM meal_drafts WHERE id = ?", (draft_id,))
            row = await cur.fetchone()
            return self._row_to_draft(row) if row else None

    async def get_active_meal_draft(
        self,
        telegram_user_id: int,
        *,
        max_age_minutes: int | None = None,
    ) -> MealDraftRecord | None:
        now_dt = utc_now()
        now = iso(now_dt)
        params: list[Any] = [telegram_user_id, now]
        age_clause = ""
        if max_age_minutes is not None:
            cutoff = iso(now_dt - timedelta(minutes=max_age_minutes))
            age_clause = " AND updated_at > ?"
            params.append(cutoff)
        async with self._connect() as conn:
            cur = await conn.execute(
                f"""
                SELECT * FROM meal_drafts
                WHERE telegram_user_id = ? AND status = 'active' AND expires_at > ?{age_clause}
                ORDER BY updated_at DESC LIMIT 1
                """,
                params,
            )
            row = await cur.fetchone()
            return self._row_to_draft(row) if row else None

    async def get_active_meal_draft_by_preview_message(
        self,
        telegram_user_id: int,
        chat_id: int,
        preview_message_id: int,
    ) -> MealDraftRecord | None:
        """Return an active, unexpired draft matching the user's chat and preview message ID."""
        now = iso(utc_now())
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM meal_drafts
                WHERE telegram_user_id = ?
                  AND chat_id = ?
                  AND preview_message_id = ?
                  AND status = 'active'
                  AND expires_at > ?
                ORDER BY id DESC LIMIT 1
                """,
                (telegram_user_id, chat_id, preview_message_id, now),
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
        ttl_minutes: int | None = None,
    ) -> None:
        fields: list[str] = ["updated_at = ?"]
        now = utc_now()
        values: list[Any] = [iso(now)]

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
        if ttl_minutes is not None:
            fields.append("expires_at = ?")
            values.append(iso(now + timedelta(minutes=ttl_minutes)))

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
    ) -> int:
        """Delete expired or finalized meal_drafts rows and return the deleted count."""
        protected = sorted(protected_draft_ids) if protected_draft_ids else []
        protection_clause = ""
        params: list[Any] = [now_iso]
        if protected:
            placeholders = ",".join("?" for _ in protected)
            protection_clause = f" AND id NOT IN ({placeholders})"
            params.extend(protected)

        cur = await conn.execute(
            f"""
            DELETE FROM meal_drafts
            WHERE ((status = 'active' AND expires_at <= ?)
               OR status IN ('saved', 'cancelled', 'expired')){protection_clause}
            """,
            params,
        )
        return cur.rowcount

    async def _purge_logged_entries_in_conn(
        self,
        conn: aiosqlite.Connection,
        *,
        now_dt: datetime,
        retention_days: int,
    ) -> int:
        cutoff = iso(now_dt - timedelta(days=max(retention_days, 1)))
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
        cutoff = iso(now_dt - timedelta(days=max(retention_days, 1)))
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
        cur = await conn.execute(
            "DELETE FROM oauth_states WHERE expires_at <= ?",
            (now_iso,),
        )
        return cur.rowcount

    async def run_periodic_cleanup(
        self,
        *,
        protected_draft_ids: set[int] | None = None,
        undo_retention_days: int = 7,
        invite_retention_days: int = INVITE_TOKEN_PURGE_DAYS,
        telemetry_retention_days: int = 90,
    ) -> CleanupStats:
        """Purge expired/finalized drafts, stale undo entries, old invites, OAuth states, and telemetry."""
        now_dt = utc_now()
        now_iso = iso(now_dt)
        async with self._connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            deleted_drafts = await self._purge_meal_drafts_in_conn(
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
            stale_announce_cutoff = iso(now_dt - timedelta(days=7))
            cur = await conn.execute(
                "DELETE FROM pending_announcements WHERE created_at <= ?",
                (stale_announce_cutoff,),
            )
            deleted_pending_announcements = cur.rowcount
            deleted_telemetry = await self._purge_telemetry_events_in_conn(
                conn,
                now_dt=now_dt,
                retention_days=telemetry_retention_days,
            )
            await conn.commit()
        return CleanupStats(
            deleted_drafts=deleted_drafts,
            deleted_logged_entries=deleted_logged,
            deleted_invite_tokens=deleted_invites,
            deleted_oauth_states=deleted_states,
            deleted_pending_announcements=deleted_pending_announcements,
            deleted_telemetry_events=deleted_telemetry,
        )

    async def create_logged_entry(
        self,
        *,
        draft_id: int | None,
        telegram_user_id: int,
        data_type: str,
        resource_names: list[str],
        summary_text: str,
        coach_tip: str = "",
        meal_type: str = "",
    ) -> LoggedEntryRecord:
        now = utc_now()
        clean_tip = coach_tip.strip()
        clean_meal_type = meal_type.strip()
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                INSERT INTO logged_entries (
                    draft_id, telegram_user_id, data_type,
                    resource_names_json, summary_text, created_at,
                    coach_tip, meal_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft_id,
                    telegram_user_id,
                    data_type,
                    self._encrypt(json.dumps(resource_names)),
                    self._encrypt(summary_text),
                    iso(now),
                    self._encrypt(clean_tip),
                    clean_meal_type,
                ),
            )
            entry_id = int(cur.lastrowid)
            row_cur = await conn.execute("SELECT * FROM logged_entries WHERE id = ?", (entry_id,))
            row = await row_cur.fetchone()
            await conn.commit()
        if row is None:
            raise LookupError(f"Logged entry {entry_id} could not be loaded after insert.")
        return self._row_to_logged_entry(row)

    async def get_logged_entry(self, entry_id: int) -> LoggedEntryRecord | None:
        async with self._connect() as conn:
            cur = await conn.execute("SELECT * FROM logged_entries WHERE id = ?", (entry_id,))
            row = await cur.fetchone()
            return self._row_to_logged_entry(row) if row else None

    async def get_recent_coach_tips(
        self,
        telegram_user_id: int,
        *,
        limit: int = 5,
        within_days: int = 7,
    ) -> list[RecentCoachTip]:
        """Return recent non-empty meal coach tips for short-term accountability memory."""
        cutoff = iso(utc_now() - timedelta(days=max(within_days, 1)))
        max_rows = max(limit, 1)
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                SELECT created_at, summary_text, meal_type, coach_tip
                FROM logged_entries
                WHERE telegram_user_id = ?
                  AND data_type = 'nutrition-log'
                  AND created_at >= ?
                  AND coach_tip != ''
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (telegram_user_id, cutoff, max_rows * 2),
            )
            rows = await cur.fetchall()

        tips: list[RecentCoachTip] = []
        for row in rows:
            tip_text = self._decrypt(str(row["coach_tip"] or "")).strip()
            if not tip_text:
                continue
            tips.append(
                RecentCoachTip(
                    created_at=parse_iso(str(row["created_at"])) or utc_now(),
                    summary_text=self._decrypt(str(row["summary_text"] or "")),
                    meal_type=str(row["meal_type"] or ""),
                    coach_tip=tip_text,
                )
            )
            if len(tips) >= max_rows:
                break
        return tips

    async def delete_logged_entry(self, entry_id: int) -> bool:
        """Delete a logged_entries row immediately after successful Undo."""
        async with self._connect() as conn:
            cur = await conn.execute("DELETE FROM logged_entries WHERE id = ?", (entry_id,))
            await conn.commit()
            return cur.rowcount > 0
