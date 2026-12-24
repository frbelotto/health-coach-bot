from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.db import Database
from app.i18n.service import I18nService
from app.telegram.jobs import check_oauth_expiry_job
from tests.conftest import TEST_FERNET_KEY, make_test_settings


@pytest.mark.asyncio
async def test_oauth_state_anti_csrf(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(777)

    await db.save_oauth_state("state-abc", 777, ttl_minutes=10)
    assert await db.consume_oauth_state("state-wrong") is None
    assert await db.consume_oauth_state("state-abc") == 777
    # Single-use state
    assert await db.consume_oauth_state("state-abc") is None


@pytest.mark.asyncio
async def test_oauth_expiry_alert_fires_on_day_6_once(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(777)
    await db.save_oauth_tokens(
        777,
        access_token="acc",
        refresh_token="ref",
        expires_in_seconds=3600,
        scope="scope1",
    )

    # Backdate refresh_issued_at to 6 days ago
    six_days_ago = (datetime.now(UTC) - timedelta(days=6, hours=1)).isoformat()
    async with db._connect() as conn:  # noqa: SLF001
        await conn.execute("UPDATE oauth_tokens SET refresh_issued_at = ?", (six_days_ago,))
        await conn.commit()

    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=777,
        google_client_id="client-id",
        oauth_testing_expiry_alert=True,
        database_path=tmp_path / "test.db",
    )
    i18n = I18nService(settings.i18n_locales_dir)
    bot_mock = SimpleNamespace(send_message=AsyncMock())
    ctx = SimpleNamespace(
        bot=bot_mock,
        bot_data={"settings": settings, "db": db, "i18n": i18n},
    )

    await check_oauth_expiry_job(ctx)
    assert bot_mock.send_message.await_count == 1

    # Second run must not resend the same alert in the same cycle
    await check_oauth_expiry_job(ctx)
    assert bot_mock.send_message.await_count == 1


@pytest.mark.asyncio
async def test_oauth_expiry_alert_24h_ttl_forbidden_and_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """check_oauth_expiry_job uses 24h TTL, marks Forbidden sent, and continues after RetryAfter."""
    from telegram.error import Forbidden, RetryAfter

    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(777)
    t1, _ = await db.create_invite_token(created_by=777, label="u2")
    await db.redeem_invite_token(t1, telegram_user_id=778)
    t2, _ = await db.create_invite_token(created_by=777, label="u3")
    await db.redeem_invite_token(t2, telegram_user_id=779)
    six_days_ago = (datetime.now(UTC) - timedelta(days=6, hours=1)).isoformat()
    for uid in (777, 778, 779):
        await db.save_oauth_tokens(
            uid,
            access_token=f"a{uid}",
            refresh_token=f"r{uid}",
            expires_in_seconds=3600,
            scope="scope1",
        )
    async with db._connect() as conn:  # noqa: SLF001
        await conn.execute("UPDATE oauth_tokens SET refresh_issued_at = ?", (six_days_ago,))
        await conn.commit()

    observed_ttls: list[int] = []
    orig_save_state = db.save_oauth_state

    async def spy_save_state(state: str, uid: int, ttl_minutes: int = 15) -> None:
        observed_ttls.append(ttl_minutes)
        await orig_save_state(state, uid, ttl_minutes=ttl_minutes)

    monkeypatch.setattr(db, "save_oauth_state", spy_save_state)
    monkeypatch.setattr("app.telegram.jobs.asyncio.sleep", AsyncMock())

    async def fake_send(**kwargs):
        cid = kwargs["chat_id"]
        if cid == 777:
            raise Forbidden("blocked")
        if cid == 778:
            raise RetryAfter(1)
        return SimpleNamespace(message_id=1)

    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=777,
        google_client_id="client-id",
        oauth_testing_expiry_alert=True,
        database_path=tmp_path / "test.db",
    )
    i18n = I18nService(settings.i18n_locales_dir)
    bot_mock = SimpleNamespace(send_message=AsyncMock(side_effect=fake_send))
    ctx = SimpleNamespace(bot=bot_mock, bot_data={"settings": settings, "db": db, "i18n": i18n})

    await check_oauth_expiry_job(ctx)

    assert observed_ttls == [24 * 60, 24 * 60, 24 * 60]
    assert (await db.get_oauth_tokens(777)).expiry_alert_sent is True
    assert (await db.get_oauth_tokens(778)).expiry_alert_sent is False
    assert (await db.get_oauth_tokens(779)).expiry_alert_sent is True
