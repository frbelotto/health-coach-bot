from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import pytest
from pydantic_ai import BinaryContent
from pydantic_ai.messages import ModelRequest, UserPromptPart

from app.ai.coach import (
    OMITTED_MEDIA_PLACEHOLDER,
    resolve_user_language,
    sanitize_history_for_storage,
)
from app.ai.models import HydrationItem, MealAnalysisResult, MealItem
from app.ai.prompts import build_analyzer_system_prompt, build_coach_system_prompt
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthAPIError
from app.google_health.models import MealType
from app.oauth_server import create_oauth_app
from app.telegram.callbacks import _cleanup_media_files, handle_callback_query
from app.telegram.handlers import cmd_language


@pytest.mark.asyncio
async def test_oauth_callback_escapes_xss_and_sets_security_headers(tmp_path: Path) -> None:
    """Verify /oauth/callback escapes error query params and sets strict security headers."""
    db = Database(tmp_path / "test.db")
    await db.init()
    settings = Settings(database_path=tmp_path / "test.db")
    app = create_oauth_app(settings, db)

    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/oauth/callback", params={"error": "<script>alert(1)</script>"})

    assert resp.status_code == 400
    assert "<script>" not in resp.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in resp.text
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("referrer-policy") == "no-referrer"


@pytest.mark.asyncio
async def test_expire_clears_message_history_and_cleanup_enforces_cache_boundary(
    tmp_path: Path,
) -> None:
    """Verify expired drafts wipe message_history_json and cleanup refuses paths outside cache."""
    cache_dir = tmp_path / "media_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    inside_file = cache_dir / "meal_inside.jpg"
    inside_file.write_bytes(b"inside")
    outside_file = tmp_path / "secret_outside.txt"
    outside_file.write_bytes(b"outside")

    db = Database(tmp_path / "test.db")
    await db.init()
    draft = await db.create_meal_draft(
        telegram_user_id=123,
        chat_id=123,
        granularity_mode="grouped",
        draft_json='{"summary_title": "Lunch"}',
        message_history_json='[{"role": "user", "base64": "AAAA"}]',
        media_paths=[str(inside_file)],
        ttl_minutes=30,
    )

    async with db._connect() as conn:  # noqa: SLF001
        past = (datetime.now(UTC) - timedelta(minutes=45)).isoformat()
        await conn.execute("UPDATE meal_drafts SET expires_at = ? WHERE id = ?", (past, draft.id))
        await conn.commit()

    stale_paths = await db.expire_and_collect_stale_media()
    assert stale_paths == [str(inside_file)]

    expired_draft = await db.get_meal_draft(draft.id)
    assert expired_draft is not None
    assert expired_draft.status == "expired"
    assert expired_draft.message_history_json is None

    _cleanup_media_files([str(inside_file), str(outside_file)], cache_dir)
    assert not inside_file.exists()
    assert outside_file.exists()


def test_sanitize_history_for_storage_strips_binary_content() -> None:
    """Verify BinaryContent audio parts are replaced with a placeholder before persistence."""
    audio_part = BinaryContent(data=b"raw-ogg-bytes", media_type="audio/ogg")
    req = ModelRequest(parts=[UserPromptPart(content=["Voice question", audio_part])])

    sanitized = sanitize_history_for_storage([req])
    assert len(sanitized) == 1
    sanitized_req = sanitized[0]
    assert isinstance(sanitized_req, ModelRequest)
    part = sanitized_req.parts[0]
    assert isinstance(part, UserPromptPart)
    assert part.content == ["Voice question", OMITTED_MEDIA_PLACEHOLDER]


@pytest.mark.asyncio
async def test_partial_save_failure_rolls_back_created_entries_and_sanitizes_reply(
    tmp_path: Path,
) -> None:
    """Verify partial save failure triggers batch_delete rollback and hides raw API error details."""
    db = Database(tmp_path / "test.db")
    await db.init()

    analysis = MealAnalysisResult(
        summary_title="Chicken & Water",
        meal_type=MealType.LUNCH,
        consumed_at_iso="2026-12-03T12:30:00-03:00",
        recommended_granularity="grouped",
        items=[
            MealItem(
                name="Grilled Chicken",
                portion_description="150g",
                calories_kcal=250.0,
                carbs_grams=0.0,
                fat_grams=5.0,
                protein_grams=45.0,
            )
        ],
        hydration=[HydrationItem(beverage_name="Water", milliliters=300.0)],
    )

    draft = await db.create_meal_draft(
        telegram_user_id=777,
        chat_id=777,
        granularity_mode="grouped",
        draft_json=analysis.model_dump_json(),
        message_history_json="[]",
        media_paths=[],
        ttl_minutes=30,
    )

    gh_client = SimpleNamespace(
        create_nutrition_log=AsyncMock(
            return_value="users/me/dataTypes/nutrition-log/dataPoints/dp-nutri-1"
        ),
        create_hydration_log=AsyncMock(
            side_effect=GoogleHealthAPIError(500, "sensitive-upstream-token-leak")
        ),
        batch_delete=AsyncMock(),
    )

    settings = Settings(
        allowed_telegram_user_id=777,
        database_path=tmp_path / "test.db",
        media_cache_dir=tmp_path / "cache",
    )

    reply_mock = AsyncMock()
    query_mock = SimpleNamespace(
        data=f"save:{draft.id}",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=reply_mock),
    )
    update = SimpleNamespace(
        callback_query=query_mock,
        effective_user=SimpleNamespace(id=777),
    )
    context = SimpleNamespace(
        bot_data={"settings": settings, "db": db, "gh_client": gh_client},
    )

    await handle_callback_query(update, context)

    gh_client.batch_delete.assert_awaited_once_with(
        "nutrition-log",
        ["users/me/dataTypes/nutrition-log/dataPoints/dp-nutri-1"],
    )
    reply_mock.assert_awaited_once()
    sent_text = reply_mock.await_args.args[0]
    assert "sensitive-upstream-token-leak" not in sent_text
    assert "rolled back" in sent_text.lower()


@pytest.mark.asyncio
async def test_language_resolution_and_prompt_injection(tmp_path: Path) -> None:
    """Verify BOT_LANGUAGE default, /language override/reset, and prompt language injection."""
    db = Database(tmp_path / "test.db")
    await db.init()
    settings = Settings(
        allowed_telegram_user_id=555,
        bot_language="en-US",
        database_path=tmp_path / "test.db",
    )

    assert await resolve_user_language(settings, db, 555) == "en-US"

    reply_html_mock = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        message=SimpleNamespace(reply_html=reply_html_mock, reply_text=AsyncMock()),
    )

    # Set preferred language via /language pt-BR
    ctx_set = SimpleNamespace(args=["pt-BR"], bot_data={"settings": settings, "db": db})
    await cmd_language(update, ctx_set)
    assert await resolve_user_language(settings, db, 555) == "pt-BR"

    # Reset preferred language via /language reset
    ctx_reset = SimpleNamespace(args=["reset"], bot_data={"settings": settings, "db": db})
    await cmd_language(update, ctx_reset)
    assert await resolve_user_language(settings, db, 555) == "en-US"

    # Verify language injection into analyzer and coach system prompts
    analyzer_prompt = build_analyzer_system_prompt("pt-BR")
    coach_prompt = build_coach_system_prompt("es-ES")
    assert "pt-BR" in analyzer_prompt
    assert "es-ES" in coach_prompt
    assert "update_user_profile_context" in coach_prompt


@pytest.mark.asyncio
async def test_localize_profile_message_caches_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify English shortcut, in-memory caching for non-English, and fallback on AI error."""
    from types import SimpleNamespace as NS

    from app.ai import coach as coach_mod

    coach_mod._PROFILE_TEXT_CACHE.clear()  # noqa: SLF001
    settings = Settings(gemini_api_key="test-key")
    base_html = "👤 <b>Coach Profile</b>\n\n🎯 <b>Goal:</b> Lose fat"

    # English returns verbatim without invoking any agent
    assert await coach_mod.localize_profile_message(settings, base_html, "en-US") == base_html

    fake_agent = SimpleNamespace(
        run=AsyncMock(return_value=NS(output="👤 <b>Perfil do Coach</b>\n\n🎯 <b>Objetivo:</b> Perder gordura"))
    )
    first = await coach_mod.localize_profile_message(
        settings,
        base_html,
        "pt-BR",
        agent=fake_agent,  # type: ignore[arg-type]
    )
    second = await coach_mod.localize_profile_message(
        settings,
        base_html,
        "pt-BR",
        agent=fake_agent,  # type: ignore[arg-type]
    )
    assert "Perfil do Coach" in first
    assert first == second
    assert fake_agent.run.await_count == 1

    # On failure, falls back gracefully to the base English HTML
    failing_agent = SimpleNamespace(run=AsyncMock(side_effect=RuntimeError("quota exceeded")))
    fallback = await coach_mod.localize_profile_message(
        settings,
        base_html,
        "es-ES",
        agent=failing_agent,  # type: ignore[arg-type]
    )
    assert fallback == base_html


@pytest.mark.asyncio
async def test_cmd_language_translates_existing_profile_and_skips_when_empty(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify /language translates stored profile fields when present and skips AI when empty."""
    from app.ai.coach import TranslatedProfileFields, translate_profile_fields

    settings = Settings(
        allowed_telegram_user_id=555,
        gemini_api_key="test-key",
        database_path=tmp_path / "test.db",
    )
    empty_res = await translate_profile_fields(
        settings,
        goal="",
        dietary_preferences="",
        restrictions="",
        notes="",
        target_language="pt-BR",
    )
    assert empty_res == TranslatedProfileFields()

    db = Database(tmp_path / "test.db")
    await db.init()
    await db.upsert_user_profile(
        555,
        goal="Build muscle",
        dietary_preferences="High protein",
        restrictions="Lactose free",
        notes="Trains at 7am",
    )

    translate_mock = AsyncMock(
        return_value=TranslatedProfileFields(
            goal="Ganhar massa muscular",
            dietary_preferences="Rica em proteínas",
            restrictions="Sem lactose",
            notes="Treina às 7h",
        )
    )
    monkeypatch.setattr("app.telegram.handlers.translate_profile_fields", translate_mock)

    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=555),
        message=SimpleNamespace(reply_html=AsyncMock(), reply_text=AsyncMock()),
    )
    ctx = SimpleNamespace(args=["pt-BR"], bot_data={"settings": settings, "db": db})
    await cmd_language(update, ctx)

    translate_mock.assert_awaited_once()
    updated = await db.get_user_profile(555)
    assert updated is not None
    assert updated.preferred_language == "pt-BR"
    assert updated.goal == "Ganhar massa muscular"
    assert updated.restrictions == "Sem lactose"


def test_telegram_app_omits_water_command(tmp_path: Path) -> None:
    """Verify /water is removed while core commands remain registered."""
    from telegram.ext import CommandHandler

    from app.google_health.client import GoogleHealthClient
    from app.main import build_telegram_application

    db = Database(tmp_path / "test.db")
    settings = Settings(
        telegram_bot_token="123456:fake-token-for-test",
        allowed_telegram_user_id=555,
        database_path=tmp_path / "test.db",
    )
    gh_client = GoogleHealthClient(settings, db)
    app = build_telegram_application(settings, db, gh_client)

    registered_commands = {
        cmd
        for handler in app.handlers[0]
        if isinstance(handler, CommandHandler)
        for cmd in handler.commands
    }
    assert "water" not in registered_commands
    assert {"start", "auth", "authcode", "today", "summary", "profile", "language"} <= registered_commands
