"""Per-user BYOK LLM config, nutrition profile, and coach style persistence."""

from __future__ import annotations

import json
from typing import Any

from pydantic import SecretStr

from app.db.base import DatabaseBase
from app.db.models import (
    _UNSET,
    UserProfileRecord,
    UserRecord,
    _iso,
    _utc_now,
)
from app.llm_types import MAX_CUSTOM_PERSONA_CHARS, AllowedProvider, UserLLMConfig


class ProfilesMixin(DatabaseBase):
    """Encrypted BYOK LLM config, user profile context, and coach persona settings."""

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
