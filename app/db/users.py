"""User accounts, identity refresh, locale, weekly summary, privacy, and offboarding."""

from __future__ import annotations

from typing import Any
from zoneinfo import ZoneInfo

from app.db.base import DatabaseBase
from app.db.models import UserRecord, _iso, _utc_now


class UsersMixin(DatabaseBase):
    """Multi-tenant user accounts, locale settings, privacy acceptance, and offboarding."""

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
            cur = await conn.execute(
                "SELECT * FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            await conn.commit()
        if row is None:
            raise LookupError(f"Admin user {telegram_user_id} could not be loaded after upsert.")
        return self._row_to_user(row)

    async def get_user(self, telegram_user_id: int) -> UserRecord | None:
        """Fetch an active user by Telegram ID, or None if unauthorized."""
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            return self._row_to_user(row) if row else None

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

    async def touch_user_identity(
        self,
        telegram_user_id: int,
        *,
        username: str | None = None,
        display_name: str | None = None,
    ) -> None:
        """Refresh stored Telegram username/display_name atomically if changed."""
        async with self._connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute(
                "SELECT username, display_name FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            if not row:
                await conn.rollback()
                return
            if (
                self._decrypt_optional(row["username"]) == username
                and self._decrypt_optional(row["display_name"]) == display_name
            ):
                await conn.rollback()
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

    async def delete_user_completely(self, telegram_user_id: int) -> bool:
        """Delete a user and cascade-purge all user-owned SQLite rows atomically."""
        async with self._connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            del_cur = await conn.execute(
                "DELETE FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            await conn.commit()
            return del_cur.rowcount > 0

    async def reset_user_personal_data(self, telegram_user_id: int) -> None:
        """Purge personal data atomically for an account while preserving role."""
        now = _iso(_utc_now())
        async with self._connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")

            for table in (
                "logged_entries",
                "meal_drafts",
                "user_profile",
                "coach_messages",
                "user_llm_config",
                "oauth_tokens",
                "oauth_states",
                "pending_announcements",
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
                    last_announced_at = NULL,
                    coach_persona = 'gentle_nutritionist',
                    coach_custom_prompt = NULL,
                    coach_history_feedback_enabled = 0,
                    coach_life_impact_enabled = 0,
                    updated_at = ?
                WHERE telegram_user_id = ?
                """,
                (now, telegram_user_id),
            )
            await conn.commit()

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
            cur = await conn.execute(
                "SELECT * FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            await conn.commit()
        if row is None:
            raise LookupError(f"User {telegram_user_id} was not found.")
        return self._row_to_user(row)

    async def mark_weekly_summary_sent(self, telegram_user_id: int, week_key: str) -> None:
        """Record the ISO week key after successful or terminal weekly summary delivery."""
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
    ) -> UserRecord:
        """Update per-user weekly summary toggle and/or custom local day and time."""
        fields: list[str] = ["updated_at = ?"]
        values: list[Any] = [_iso(_utc_now())]

        if enabled is not None:
            fields.append("weekly_summary_enabled = ?")
            values.append(1 if enabled else 0)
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
            cur = await conn.execute(
                "SELECT * FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            await conn.commit()
        if row is None:
            raise LookupError(f"User {telegram_user_id} was not found.")
        return self._row_to_user(row)

    async def mark_privacy_accepted(self, telegram_user_id: int) -> UserRecord:
        """Record explicit user acceptance of the privacy and non-medical notice."""
        now = _iso(_utc_now())
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                UPDATE users
                SET privacy_accepted_at = COALESCE(privacy_accepted_at, ?),
                    updated_at = ?
                WHERE telegram_user_id = ?
                RETURNING *
                """,
                (now, now, telegram_user_id),
            )
            row = await cur.fetchone()
            await conn.commit()
        if row is None:
            raise ValueError(f"Unknown user: {telegram_user_id}")
        return self._row_to_user(row)

    async def list_onboarded_users(
        self,
        *,
        exclude_user_id: int | None = None,
    ) -> list[UserRecord]:
        """Return all users who completed language and timezone onboarding."""
        async with self._connect() as conn:
            if exclude_user_id is not None:
                cur = await conn.execute(
                    """
                    SELECT * FROM users
                    WHERE language_code IS NOT NULL
                      AND iana_timezone IS NOT NULL
                      AND telegram_user_id != ?
                    ORDER BY created_at ASC
                    """,
                    (exclude_user_id,),
                )
            else:
                cur = await conn.execute(
                    """
                    SELECT * FROM users
                    WHERE language_code IS NOT NULL
                      AND iana_timezone IS NOT NULL
                    ORDER BY created_at ASC
                    """
                )
            rows = await cur.fetchall()
            return [self._row_to_user(row) for row in rows]
