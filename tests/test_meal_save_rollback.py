from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet
from telegram import InlineKeyboardMarkup

from app.ai.models import HydrationItem, MealAnalysisResult, MealItem
from app.config import Settings
from app.google_health.models import DailyHealthSummary, MealType
from app.google_health.scoped import GoogleHealthAPIError
from app.i18n.service import I18nService
from app.telegram.callbacks import handle_callback_query
from app.telegram.state import get_in_flight_drafts
from tests.conftest import (
    make_callback_update,
    make_context,
    make_db,
    make_test_settings,
)


def _load_en_i18n(tmp_path: Path) -> tuple[Settings, I18nService]:
    settings = make_test_settings(tmp_path, admin_telegram_user_id=777)
    i18n = I18nService(settings.i18n_locales_dir)
    return settings, i18n


@pytest.mark.asyncio
async def test_fernet_encryption_roundtrip_and_draft_cleanup(tmp_path: Path) -> None:
    key = Fernet.generate_key().decode("utf-8")
    db = await make_db(tmp_path, admin_id=999, encryption_key=key)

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

    draft = await db.create_meal_draft(
        telegram_user_id=999,
        chat_id=999,
        granularity_mode="separated",
        draft_json='{"summary_title": "Almoço"}',
        message_history_json="[]",
        ttl_minutes=30,
    )
    assert draft.status == "active"
    active = await db.get_active_meal_draft(999)
    assert active is not None
    assert active.id == draft.id

    # Simulate expiration by pushing expires_at into the past
    async with db._connect() as conn:
        past = (datetime.now(UTC) - timedelta(minutes=40)).isoformat()
        await conn.execute("UPDATE meal_drafts SET expires_at = ? WHERE id = ?", (past, draft.id))
        await conn.commit()

    stats = await db.run_periodic_cleanup()
    assert stats.deleted_drafts == 1
    assert await db.get_active_meal_draft(999) is None


@pytest.mark.asyncio
async def test_user_profile_upsert(tmp_path: Path) -> None:
    db = await make_db(tmp_path, admin_id=101)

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


@pytest.mark.asyncio
async def test_expire_deletes_expired_draft_and_history(tmp_path: Path) -> None:
    """Verify periodic cleanup deletes expired drafts including message_history_json."""
    db = await make_db(tmp_path, admin_id=123)
    draft = await db.create_meal_draft(
        telegram_user_id=123,
        chat_id=123,
        granularity_mode="grouped",
        draft_json='{"summary_title": "Lunch"}',
        message_history_json='[{"role": "user", "base64": "AAAA"}]',
        ttl_minutes=30,
    )

    async with db._connect() as conn:
        past = (datetime.now(UTC) - timedelta(minutes=45)).isoformat()
        await conn.execute("UPDATE meal_drafts SET expires_at = ? WHERE id = ?", (past, draft.id))
        await conn.commit()

    stats = await db.run_periodic_cleanup()
    assert stats.deleted_drafts == 1
    assert await db.get_meal_draft(draft.id) is None


@pytest.mark.asyncio
async def test_partial_save_failure_rolls_back_created_entries_and_sanitizes_reply(
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Verify partial save failure triggers batch_delete rollback and hides raw API error details."""
    db = await make_db(tmp_path, admin_id=777)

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

    settings = make_test_settings(tmp_path, admin_telegram_user_id=777)
    update = make_callback_update(f"save:{draft.id}", user_id=777)
    context = make_context(settings=settings, db=db, gh_client=gh_client, i18n=i18n)

    await handle_callback_query(update, context)

    gh_client.batch_delete.assert_awaited_once_with(
        "nutrition-log",
        ["users/me/dataTypes/nutrition-log/dataPoints/dp-nutri-1"],
    )
    reply_mock = update.callback_query.message.reply_text
    reply_mock.assert_awaited_once()
    sent_text = reply_mock.await_args.args[0]
    assert "sensitive-upstream-token-leak" not in sent_text
    assert "rolled back" in sent_text.lower()


@pytest.mark.asyncio
async def test_save_callback_appends_post_save_daily_totals_and_ignores_fetch_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify save callback appends deterministic today totals (0 LLM) and skips cleanly on error."""
    settings, i18n = _load_en_i18n(tmp_path)
    db = await make_db(tmp_path, admin_id=777, db_path=settings.database_path)
    analysis = MealAnalysisResult(
        summary_title="Chicken Bowl",
        meal_type=MealType.LUNCH,
        consumed_at_iso="2026-12-07T12:30:00Z",
        recommended_granularity="grouped",
        items=[
            MealItem(
                name="Chicken Bowl",
                portion_description="1 bowl",
                calories_kcal=550.0,
                carbs_grams=50.0,
                fat_grams=15.0,
                protein_grams=48.0,
            )
        ],
    )
    gh_client = SimpleNamespace(
        create_nutrition_log=AsyncMock(
            return_value="users/me/dataTypes/nutrition-log/dataPoints/dp-nutri-1"
        ),
        create_hydration_log=AsyncMock(),
        batch_delete=AsyncMock(),
    )
    context = make_context(settings=settings, db=db, gh_client=gh_client, i18n=i18n)

    d1 = await db.create_meal_draft(
        telegram_user_id=777,
        chat_id=777,
        granularity_mode="grouped",
        draft_json=analysis.model_dump_json(),
        message_history_json="[]",
        ttl_minutes=30,
    )
    monkeypatch.setattr(
        "app.telegram.features.meal_callbacks.get_today_meal_context",
        AsyncMock(
            return_value=DailyHealthSummary(
                day=date(2026, 12, 7),
                calories_consumed_kcal=1650.0,
                protein_grams=120.0,
                carbs_grams=140.0,
                fat_grams=50.0,
                hydration_ml=2000.0,
                total_calories_kcal=2350.0,
            )
        ),
    )
    u1 = make_callback_update(f"save:{d1.id}", user_id=777)
    await handle_callback_query(u1, context)
    saved_msg = u1.callback_query.edit_message_text.await_args.kwargs["text"]
    assert all(
        tok in saved_msg for tok in ("Today so far:", "1650 kcal", "2000 ml", "Burned: 2350 kcal")
    )

    d2 = await db.create_meal_draft(
        telegram_user_id=777,
        chat_id=777,
        granularity_mode="grouped",
        draft_json=analysis.model_dump_json(),
        message_history_json="[]",
        ttl_minutes=30,
    )
    monkeypatch.setattr(
        "app.telegram.features.meal_callbacks.get_today_meal_context",
        AsyncMock(side_effect=RuntimeError("transient failure")),
    )
    u2 = make_callback_update(f"save:{d2.id}", user_id=777)
    await handle_callback_query(u2, context)
    saved_msg2 = u2.callback_query.edit_message_text.await_args.kwargs["text"]
    assert "Saved to Google Health!" in saved_msg2 and "Today so far:" not in saved_msg2


@pytest.mark.asyncio
async def test_empty_meal_draft_parses_but_save_is_rejected(tmp_path: Path) -> None:
    """Empty meal draft parses cleanly with is_empty=True, while save rejects without GH calls."""
    analysis = MealAnalysisResult(
        summary_title="Empty",
        consumed_at_iso="2026-12-25T12:00:00Z",
        items=[],
        hydration=[],
    )
    assert analysis.is_empty is True

    settings, i18n = _load_en_i18n(tmp_path)
    db = await make_db(tmp_path, admin_id=777, db_path=settings.database_path)
    draft = await db.create_meal_draft(
        telegram_user_id=777,
        chat_id=777,
        granularity_mode="grouped",
        draft_json=analysis.model_dump_json(),
        message_history_json="[]",
        ttl_minutes=30,
    )
    gh_client = SimpleNamespace(
        create_nutrition_log=AsyncMock(),
        create_hydration_log=AsyncMock(),
        batch_delete=AsyncMock(),
    )
    update = make_callback_update(f"save:{draft.id}", user_id=777, message_id=10)
    context = make_context(settings=settings, db=db, gh_client=gh_client, i18n=i18n)

    await handle_callback_query(update, context)

    gh_client.create_nutrition_log.assert_not_awaited()
    gh_client.create_hydration_log.assert_not_awaited()
    gh_client.batch_delete.assert_not_awaited()
    assert await db.get_meal_draft(draft.id) is not None
    edit_mock = update.callback_query.edit_message_text
    assert edit_mock.await_args.kwargs["text"] == i18n.msg("callbacks.empty_draft")
    reply_markup = edit_mock.await_args.kwargs["reply_markup"]
    assert isinstance(reply_markup, InlineKeyboardMarkup)
    assert len(reply_markup.inline_keyboard) == 1
    assert len(reply_markup.inline_keyboard[0]) == 1
    cancel_btn = reply_markup.inline_keyboard[0][0]
    assert cancel_btn.text == i18n.button("cancel")
    assert cancel_btn.callback_data == f"cancel:{draft.id}"
    assert draft.id not in get_in_flight_drafts(context.bot_data)


@pytest.mark.asyncio
async def test_partial_save_403_includes_rollback_note(tmp_path: Path) -> None:
    """Partial save failing on hydration with 403 preserves rollback note in missing-scope reply."""
    settings, i18n = _load_en_i18n(tmp_path)
    db = await make_db(tmp_path, admin_id=777, db_path=settings.database_path)

    analysis = MealAnalysisResult(
        summary_title="Chicken & Water",
        meal_type=MealType.LUNCH,
        consumed_at_iso="2026-12-25T12:30:00Z",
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
        ttl_minutes=30,
    )
    gh_client = SimpleNamespace(
        create_nutrition_log=AsyncMock(
            return_value="users/me/dataTypes/nutrition-log/dataPoints/dp-nutri-403"
        ),
        create_hydration_log=AsyncMock(side_effect=GoogleHealthAPIError(403, "forbidden")),
        batch_delete=AsyncMock(),
    )
    update = make_callback_update(f"save:{draft.id}", user_id=777)
    context = make_context(settings=settings, db=db, gh_client=gh_client, i18n=i18n)

    await handle_callback_query(update, context)

    gh_client.batch_delete.assert_awaited_once_with(
        "nutrition-log",
        ["users/me/dataTypes/nutrition-log/dataPoints/dp-nutri-403"],
    )
    reply_mock = update.callback_query.message.reply_text
    reply_mock.assert_awaited_once()
    sent_text = reply_mock.await_args.args[0]
    assert i18n.msg("callbacks.rollback_success") in sent_text
    assert "Missing Google Health write permission" in sent_text
