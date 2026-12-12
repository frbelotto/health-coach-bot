from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import Settings
from app.db import Database
from app.i18n.service import I18nService
from app.telegram.jobs import check_oauth_expiry_job
from tests.conftest import TEST_FERNET_KEY


@pytest.mark.asyncio
async def test_oauth_state_anti_csrf(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()

    await db.save_oauth_state("state-abc", ttl_minutes=10)
    assert await db.consume_oauth_state("state-wrong") is False
    assert await db.consume_oauth_state("state-abc") is True
    # Single-use state
    assert await db.consume_oauth_state("state-abc") is False


@pytest.mark.asyncio
async def test_oauth_expiry_alert_fires_on_day_6_once(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.save_oauth_tokens(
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

    settings = Settings(
        _env_file=None,
        admin_telegram_user_id=777,
        google_client_id="client-id",
        public_base_url="https://vps.tail.ts.net",
        database_path=tmp_path / "test.db",
        i18n_config_dir=tmp_path / "i18n",
        i18n_locales_dir=tmp_path / "locales",
    )
    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    i18n.load()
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
