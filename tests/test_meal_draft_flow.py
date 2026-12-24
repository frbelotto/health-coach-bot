from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from app.db import Database
from tests.conftest import TEST_FERNET_KEY


@pytest.mark.asyncio
async def test_fernet_encryption_roundtrip_and_draft_cleanup(tmp_path: Path) -> None:
    key = Fernet.generate_key().decode("utf-8")
    db = Database(tmp_path / "test.db", encryption_key=key)
    await db.init()
    await db.ensure_admin_user(999)

    await db.save_oauth_tokens(
        999,
        access_token="acc-secret",
        refresh_token="ref-secret",
        expires_in_seconds=3600,
        scope="scope1",
    )
    tokens = await db.get_oauth_tokens(999)
    assert tokens is not None
    assert tokens.access_token == "acc-secret"
    assert tokens.refresh_token == "ref-secret"

    media_file = tmp_path / "meal.jpg"
    media_file.write_bytes(b"fake-jpg")

    draft = await db.create_meal_draft(
        telegram_user_id=999,
        chat_id=999,
        granularity_mode="separated",
        draft_json='{"summary_title": "Almoço"}',
        message_history_json="[]",
        media_paths=[str(media_file)],
        ttl_minutes=30,
    )
    assert draft.status == "active"
    active = await db.get_active_meal_draft(999)
    assert active is not None
    assert active.id == draft.id

    # Simulate expiration by pushing expires_at into the past
    async with db._connect() as conn:  # noqa: SLF001
        past = (datetime.now(UTC) - timedelta(minutes=40)).isoformat()
        await conn.execute("UPDATE meal_drafts SET expires_at = ? WHERE id = ?", (past, draft.id))
        await conn.commit()

    stats = await db.run_periodic_cleanup()
    assert stats.stale_media_paths == [str(media_file)]
    assert await db.get_active_meal_draft(999) is None


@pytest.mark.asyncio
async def test_user_profile_upsert(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(101)

    profile = await db.upsert_user_profile(
        101,
        goal="Build muscle",
        restrictions="Lactose-free",
    )
    assert profile.goal == "Build muscle"
    assert profile.restrictions == "Lactose-free"

    updated = await db.upsert_user_profile(101, notes="Trains at 7am")
    assert updated.goal == "Build muscle"
    assert updated.notes == "Trains at 7am"
