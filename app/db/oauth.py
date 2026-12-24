"""OAuth CSRF state tokens and Google Health credential persistence."""

from __future__ import annotations

from datetime import timedelta

from app.db.base import DatabaseBase
from app.db.crypto import hash_oauth_state
from app.db.models import OAuthTokenRecord, UserRecord, _iso, _utc_now


class OAuthMixin(DatabaseBase):
    """Per-user Google Health OAuth states and encrypted token storage."""

    async def save_oauth_state(
        self,
        state: str,
        telegram_user_id: int,
        ttl_minutes: int = 15,
    ) -> None:
        """Persist a short-lived OAuth CSRF state hash bound to a specific Telegram user."""
        expires_at = _iso(_utc_now() + timedelta(minutes=ttl_minutes))
        state_hash = hash_oauth_state(state)
        async with self._connect() as conn:
            await conn.execute("DELETE FROM oauth_states WHERE expires_at < ?", (_iso(_utc_now()),))
            await conn.execute(
                "INSERT OR REPLACE INTO oauth_states (state, telegram_user_id, expires_at) VALUES (?, ?, ?)",
                (state_hash, telegram_user_id, expires_at),
            )
            await conn.commit()

    async def consume_oauth_state(self, state: str) -> int | None:
        """Atomically consume a one-time OAuth state and return its bound user ID if unexpired."""
        if not state:
            return None
        now = _iso(_utc_now())
        state_hash = hash_oauth_state(state)
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                DELETE FROM oauth_states
                WHERE state = ?
                RETURNING telegram_user_id, expires_at
                """,
                (state_hash,),
            )
            row = await cur.fetchone()
            await conn.commit()
        if not row or str(row["expires_at"]) < now:
            return None
        return int(row["telegram_user_id"])

    async def save_oauth_tokens(
        self,
        telegram_user_id: int,
        *,
        access_token: str,
        refresh_token: str,
        expires_in_seconds: int,
        scope: str,
        reset_refresh_issued_at: bool = True,
    ) -> None:
        """Encrypt and persist Google Health OAuth tokens atomically for a single user."""
        now = _utc_now()
        expires_at = now + timedelta(seconds=max(expires_in_seconds - 60, 30))

        async with self._connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute(
                "SELECT * FROM oauth_tokens WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            existing_row = await cur.fetchone()
            existing = self._row_to_oauth_record(existing_row) if existing_row else None

            if reset_refresh_issued_at or existing is None:
                refresh_issued_at = now
                expiry_alert_sent = 0
            else:
                refresh_issued_at = existing.refresh_issued_at
                expiry_alert_sent = 1 if existing.expiry_alert_sent else 0

            await conn.execute(
                """
                INSERT INTO oauth_tokens (
                    telegram_user_id, access_token, refresh_token, expires_at,
                    refresh_issued_at, scope, expiry_alert_sent, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET
                    access_token = excluded.access_token,
                    refresh_token = excluded.refresh_token,
                    expires_at = excluded.expires_at,
                    refresh_issued_at = excluded.refresh_issued_at,
                    scope = excluded.scope,
                    expiry_alert_sent = excluded.expiry_alert_sent,
                    updated_at = excluded.updated_at
                """,
                (
                    telegram_user_id,
                    self._encrypt(access_token),
                    self._encrypt(refresh_token),
                    _iso(expires_at),
                    _iso(refresh_issued_at),
                    scope,
                    expiry_alert_sent,
                    _iso(now),
                ),
            )
            await conn.commit()

    async def get_oauth_tokens(self, telegram_user_id: int) -> OAuthTokenRecord | None:
        """Retrieve and decrypt OAuth tokens for a specific user."""
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT * FROM oauth_tokens WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            return self._row_to_oauth_record(row) if row else None

    async def delete_oauth_tokens(self, telegram_user_id: int) -> bool:
        """Remove OAuth tokens and pending OAuth states for a user."""
        async with self._connect() as conn:
            await conn.execute(
                "DELETE FROM oauth_states WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            cur = await conn.execute(
                "DELETE FROM oauth_tokens WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            await conn.commit()
            return cur.rowcount > 0

    async def list_connected_oauth_users(self) -> list[tuple[UserRecord, OAuthTokenRecord]]:
        """List all users with connected Google Health OAuth tokens."""
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                SELECT
                    u.*,
                    t.telegram_user_id AS t_telegram_user_id,
                    t.access_token AS t_access_token,
                    t.refresh_token AS t_refresh_token,
                    t.expires_at AS t_expires_at,
                    t.refresh_issued_at AS t_refresh_issued_at,
                    t.scope AS t_scope,
                    t.expiry_alert_sent AS t_expiry_alert_sent
                FROM oauth_tokens t
                INNER JOIN users u ON u.telegram_user_id = t.telegram_user_id
                ORDER BY u.created_at ASC
                """
            )
            rows = await cur.fetchall()
            return [
                (self._row_to_user(row), self._row_to_oauth_record(row, prefix="t_"))
                for row in rows
            ]

    async def mark_oauth_expiry_alert_sent(self, telegram_user_id: int) -> None:
        """Mark the 6-day Testing-mode OAuth expiry alert as sent for a user."""
        async with self._connect() as conn:
            await conn.execute(
                "UPDATE oauth_tokens SET expiry_alert_sent = 1 WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            await conn.commit()
