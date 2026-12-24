"""Admin announcements queue and persisted Coach conversation history."""

from __future__ import annotations

from datetime import UTC, datetime

from app.db.base import DatabaseBase
from app.db.models import PendingAnnouncementRecord, UserRecord, _iso, _parse_iso, _utc_now


class MessagingMixin(DatabaseBase):
    """Per-user broadcast cooldowns, queued announcements, and Coach chat history."""

    async def mark_user_announced(
        self,
        telegram_user_id: int,
        *,
        announced_at: datetime | None = None,
    ) -> None:
        """Record the timestamp when a user was last sent an admin /announce broadcast."""
        ts = _iso(announced_at or _utc_now())
        async with self._connect() as conn:
            await conn.execute(
                """
                UPDATE users
                SET last_announced_at = ?,
                    updated_at = ?
                WHERE telegram_user_id = ?
                """,
                (ts, ts, telegram_user_id),
            )
            await conn.commit()

    async def enqueue_pending_announcement(
        self,
        *,
        telegram_user_id: int,
        message_text: str,
        deliver_after: datetime,
    ) -> PendingAnnouncementRecord:
        """Encrypt and queue an off-hours /announce message for local business-hours delivery."""
        now = _utc_now()
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                INSERT INTO pending_announcements (
                    telegram_user_id, message_text, deliver_after, created_at
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    telegram_user_id,
                    self._encrypt(message_text),
                    _iso(deliver_after),
                    _iso(now),
                ),
            )
            ann_id = int(cur.lastrowid)
            await conn.commit()
        return PendingAnnouncementRecord(
            id=ann_id,
            telegram_user_id=telegram_user_id,
            message_text=message_text,
            deliver_after=deliver_after.astimezone(UTC),
            created_at=now,
        )

    async def list_due_pending_announcements(
        self,
        *,
        now_utc: datetime | None = None,
    ) -> list[tuple[PendingAnnouncementRecord, UserRecord]]:
        """Return queued announcements whose ``deliver_after`` timestamp is due."""
        now_iso = _iso(now_utc or _utc_now())
        async with self._connect() as conn:
            cur = await conn.execute(
                """
                SELECT
                    p.id AS p_id,
                    p.telegram_user_id AS p_telegram_user_id,
                    p.message_text AS p_message_text,
                    p.deliver_after AS p_deliver_after,
                    p.created_at AS p_created_at,
                    u.*
                FROM pending_announcements p
                INNER JOIN users u ON u.telegram_user_id = p.telegram_user_id
                WHERE p.deliver_after <= ?
                ORDER BY p.deliver_after ASC
                """,
                (now_iso,),
            )
            rows = await cur.fetchall()

        results: list[tuple[PendingAnnouncementRecord, UserRecord]] = []
        for row in rows:
            rec = PendingAnnouncementRecord(
                id=int(row["p_id"]),
                telegram_user_id=int(row["p_telegram_user_id"]),
                message_text=self._decrypt(str(row["p_message_text"])),
                deliver_after=_parse_iso(str(row["p_deliver_after"])) or _utc_now(),
                created_at=_parse_iso(str(row["p_created_at"])) or _utc_now(),
            )
            results.append((rec, self._row_to_user(row)))
        return results

    async def list_pending_announcement_user_ids(self) -> set[int]:
        """Return the set of user IDs that currently have a queued /announce message."""
        async with self._connect() as conn:
            cur = await conn.execute("SELECT DISTINCT telegram_user_id FROM pending_announcements")
            rows = await cur.fetchall()
            return {int(row["telegram_user_id"]) for row in rows}

    async def count_pending_announcements(self) -> int:
        """Return the total number of queued /announce messages."""
        async with self._connect() as conn:
            cur = await conn.execute("SELECT COUNT(*) AS cnt FROM pending_announcements")
            row = await cur.fetchone()
            return int(row["cnt"]) if row else 0

    async def delete_pending_announcement(self, announcement_id: int) -> bool:
        """Delete a queued /announce row after delivery or permanent failure."""
        async with self._connect() as conn:
            cur = await conn.execute(
                "DELETE FROM pending_announcements WHERE id = ?",
                (announcement_id,),
            )
            await conn.commit()
            return cur.rowcount > 0

    async def clear_coach_messages(self, telegram_user_id: int) -> None:
        """Delete persisted Coach chat history for a user so persona changes take effect immediately."""
        async with self._connect() as conn:
            await conn.execute(
                "DELETE FROM coach_messages WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            await conn.commit()

    async def get_coach_messages_json(self, telegram_user_id: int) -> str | None:
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT messages_json FROM coach_messages WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            row = await cur.fetchone()
            return self._decrypt(str(row["messages_json"])) if row else None

    async def save_coach_messages_json(self, telegram_user_id: int, messages_json: str) -> None:
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO coach_messages (telegram_user_id, messages_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET
                    messages_json = excluded.messages_json,
                    updated_at = excluded.updated_at
                """,
                (telegram_user_id, self._encrypt(messages_json), _iso(_utc_now())),
            )
            await conn.commit()
