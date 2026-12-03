from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import Settings
from app.db import Database
from app.telegram.jobs import check_oauth_expiry_job


@pytest.mark.asyncio
async def test_oauth_state_anti_csrf(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    await db.init()

    await db.save_oauth_state("state-abc", ttl_minutes=10)
    assert await db.consume_oauth_state("state-wrong") is False
    assert await db.consume_oauth_state("state-abc") is True
    # Uso único
    assert await db.consume_oauth_state("state-abc") is False


@pytest.mark.asyncio
async def test_oauth_expiry_alert_fires_on_day_6_once(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    await db.init()
    await db.save_oauth_tokens(
        access_token="acc",
        refresh_token="ref",
        expires_in_seconds=3600,
        scope="scope1",
    )

    # Retrocede refresh_issued_at para 6 dias atrás
    six_days_ago = (datetime.now(UTC) - timedelta(days=6, hours=1)).isoformat()
    async with db._connect() as conn:  # noqa: SLF001
        await conn.execute("UPDATE oauth_tokens SET refresh_issued_at = ?", (six_days_ago,))
        await conn.commit()

    settings = Settings(
        allowed_telegram_user_id=777,
        google_client_id="client-id",
        public_base_url="https://vps.tail.ts.net",
        database_path=tmp_path / "test.db",
    )
    bot_mock = SimpleNamespace(send_message=AsyncMock())
    ctx = SimpleNamespace(
        bot=bot_mock,
        bot_data={"settings": settings, "db": db},
    )

    await check_oauth_expiry_job(ctx)
    assert bot_mock.send_message.await_count == 1

    # Segunda execução não deve reenviar o mesmo alerta no mesmo ciclo
    await check_oauth_expiry_job(ctx)
    assert bot_mock.send_message.await_count == 1
