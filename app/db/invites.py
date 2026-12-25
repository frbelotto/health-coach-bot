"""Invite token creation, atomic redemption, and pending-count queries."""

from __future__ import annotations

import secrets
from datetime import timedelta

from app.db.base import DatabaseBase
from app.db.crypto import hash_invite_token
from app.db.models import InviteTokenRecord, _iso, _utc_now


class InvitesMixin(DatabaseBase):
    """Single-use invite token lifecycle persisted with SHA-256 hashes."""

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
