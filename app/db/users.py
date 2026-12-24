"""User accounts, invite tokens, BYOK LLM config, profile, and coach settings."""

from __future__ import annotations

import json
import secrets
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import SecretStr

from app.ai.providers import AllowedProvider, UserLLMConfig
from app.db.base import DatabaseBase
from app.db.crypto import hash_invite_token
from app.db.models import (
    _UNSET,
    MAX_CUSTOM_PERSONA_CHARS,
    InviteTokenRecord,
    UserProfileRecord,
    UserRecord,
    _iso,
    _utc_now,
)


class UsersMixin(DatabaseBase):
    """Multi-tenant user management, invite redemption, BYOK config, and profiles."""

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
        if row is None:
            raise LookupError("Invite token could not be loaded after insert.")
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
        """Atomically redeem an invite token and register the new member, enforcing max_users.

        Constraints:
            - Runs inside ``BEGIN IMMEDIATE`` (plus ``_invite_lock``) so capacity
              checks and single-use updates remain atomic across concurrent callers.
        """
        if not raw_token.strip():
            return "invalid", None

        token_hash = hash_invite_token(raw_token.strip())
        now_dt = _utc_now()
        now = _iso(now_dt)

        async with self._invite_lock, self._connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                existing_cur = await conn.execute(
                    "SELECT 1 FROM users WHERE telegram_user_id = ?",
                    (telegram_user_id,),
                )
                if await existing_cur.fetchone() is not None:
                    await conn.rollback()
                    return "already_member", None

                inv_cur = await conn.execute(
                    "SELECT * FROM invite_tokens WHERE token_hash = ?",
                    (token_hash,),
                )
                inv_row = await inv_cur.fetchone()
                if not inv_row:
                    await conn.rollback()
                    return "invalid", None

                invite = self._row_to_invite(inv_row)
                if invite.used_by is not None:
                    await conn.rollback()
                    return "used", invite
                if invite.expires_at <= now_dt:
                    await conn.rollback()
                    return "expired", invite

                cnt_cur = await conn.execute("SELECT COUNT(*) AS cnt FROM users")
                cnt_row = await cnt_cur.fetchone()
                active_count = int(cnt_row["cnt"]) if cnt_row else 0
                if active_count >= max_users:
                    await conn.rollback()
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
                    await conn.rollback()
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
            except Exception:
                await conn.rollback()
                raise

        if final_row is None:
            raise LookupError("Invite token could not be loaded after redemption.")
        return "ok", self._row_to_invite(final_row)

    async def delete_user_completely(self, telegram_user_id: int) -> tuple[bool, list[str]]:
        """Delete a user and cascade-purge all user-owned SQLite rows atomically."""
        async with self._connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            paths = await self._collect_user_media_paths(conn, telegram_user_id)
            del_cur = await conn.execute(
                "DELETE FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            await conn.commit()
            return del_cur.rowcount > 0, paths

    async def reset_user_personal_data(self, telegram_user_id: int) -> list[str]:
        """Purge personal data atomically for an account while preserving role."""
        now = _iso(_utc_now())
        async with self._connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            paths = await self._collect_user_media_paths(conn, telegram_user_id)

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
            cur = await conn.execute(
                "SELECT * FROM users WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            await conn.commit()
        if row is None:
            raise LookupError(f"User {telegram_user_id} was not found.")
        return self._row_to_user(row)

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

    async def get_user_profile(self, telegram_user_id: int) -> UserProfileRecord | None:
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM user_profile WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            return self._row_to_user_profile(row) if row else None

    async def upsert_user_profile(
        self,
        telegram_user_id: int,
        *,
        goal: str | None = None,
        dietary_preferences: str | None = None,
        restrictions: str | None = None,
        notes: str | None = None,
        routine_and_training: str | None = None,
        active_plan: str | None = None,
    ) -> UserProfileRecord:
        now = _iso(_utc_now())
        async with self._connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute(
                "SELECT * FROM user_profile WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            existing_row = await cur.fetchone()
            existing = self._row_to_user_profile(existing_row) if existing_row else None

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
            new_routine = (
                routine_and_training
                if routine_and_training is not None
                else (existing.routine_and_training if existing else "")
            )
            new_plan = (
                active_plan
                if active_plan is not None
                else (existing.active_plan if existing else "")
            )

            await conn.execute(
                """
                INSERT INTO user_profile (
                    telegram_user_id, goal, dietary_preferences, restrictions, notes,
                    routine_and_training, active_plan, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET
                    goal = excluded.goal,
                    dietary_preferences = excluded.dietary_preferences,
                    restrictions = excluded.restrictions,
                    notes = excluded.notes,
                    routine_and_training = excluded.routine_and_training,
                    active_plan = excluded.active_plan,
                    updated_at = excluded.updated_at
                """,
                (
                    telegram_user_id,
                    self._encrypt(new_goal),
                    self._encrypt(new_prefs),
                    self._encrypt(new_restr),
                    self._encrypt(new_notes),
                    self._encrypt(new_routine),
                    self._encrypt(new_plan),
                    now,
                ),
            )
            final_cur = await conn.execute(
                "SELECT * FROM user_profile WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            final_row = await final_cur.fetchone()
            await conn.commit()
        if final_row is None:
            raise LookupError(f"User profile for {telegram_user_id} could not be loaded.")
        return self._row_to_user_profile(final_row)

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

    async def update_user_coach_settings(
        self,
        telegram_user_id: int,
        *,
        persona: str | None = None,
        custom_prompt: Any = _UNSET,
        history_feedback_enabled: bool | None = None,
        life_impact_enabled: bool | None = None,
    ) -> UserRecord:
        """Update per-user Coach Style persona and independent opt-in modifiers.

        Constraints:
            - Validates ``custom_prompt`` length <= ``MAX_CUSTOM_PERSONA_CHARS``.
            - Encrypts non-empty ``custom_prompt`` at rest with Fernet.
        """
        fields: list[str] = ["updated_at = ?"]
        values: list[Any] = [_iso(_utc_now())]

        if persona is not None:
            fields.append("coach_persona = ?")
            values.append(persona.strip())
        if custom_prompt is not _UNSET:
            if custom_prompt is None:
                fields.append("coach_custom_prompt = ?")
                values.append(None)
            else:
                cleaned = str(custom_prompt).strip()
                if len(cleaned) > MAX_CUSTOM_PERSONA_CHARS:
                    raise ValueError(
                        f"Custom persona prompt must be {MAX_CUSTOM_PERSONA_CHARS} characters or fewer."
                    )
                fields.append("coach_custom_prompt = ?")
                values.append(self._encrypt_optional(cleaned or None))
        if history_feedback_enabled is not None:
            fields.append("coach_history_feedback_enabled = ?")
            values.append(1 if history_feedback_enabled else 0)
        if life_impact_enabled is not None:
            fields.append("coach_life_impact_enabled = ?")
            values.append(1 if life_impact_enabled else 0)

        values.append(telegram_user_id)
        async with self._connect() as conn:
            await conn.execute(
                f"UPDATE users SET {', '.join(fields)} WHERE telegram_user_id = ?",
                values,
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
