from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from pydantic_ai import BinaryContent
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, UserPromptPart

from app.ai.models import IntentKind, IntentRoute, MealAnalysisResult
from app.config import Settings
from app.db import Database, hash_oauth_state
from app.google_health.scoped import GoogleHealthAPIError
from app.i18n.service import TEMPLATES_DIR, I18nService
from app.telegram.callbacks import handle_callback_query
from app.telegram.features.meals import send_new_draft_preview
from app.telegram.handlers import handle_photo, handle_text
from app.telegram.jobs import periodic_cleanup_job
from app.telegram.retry import RetryQueueService, RetryTask, RetryTaskStatus
from tests.conftest import (
    make_callback_update,
    make_context,
    make_db,
    make_test_settings,
    make_update,
)
from tests.conftest import make_sample_meal as _sample_meal
from tests.conftest import make_test_jpeg_bytes as _make_jpeg_bytes


@pytest.mark.asyncio
async def test_handle_photo_preserves_refine_image_context_in_memory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    settings: Settings,
    i18n: I18nService,
) -> None:
    """handle_photo() keeps image context in memory so refine_meal() keeps BinaryContent."""
    db = await make_db(tmp_path, with_llm=True)

    jpeg_bytes = _make_jpeg_bytes()
    serialized_history = ModelMessagesTypeAdapter.dump_json(
        [
            ModelRequest(
                parts=[
                    UserPromptPart(
                        content=[
                            "Meal photo",
                            BinaryContent(data=jpeg_bytes, media_type="image/jpeg"),
                        ]
                    )
                ]
            )
        ]
    ).decode("utf-8")

    monkeypatch.setattr(
        "app.telegram.features.meals.analyze_new_meal",
        AsyncMock(return_value=(_sample_meal("Salmon Plate"), serialized_history)),
    )

    captured_previous_history: list[str | None] = []

    async def fake_refine(*_args: object, **kwargs: object) -> tuple[MealAnalysisResult, str]:
        captured_previous_history.append(kwargs.get("previous_history_json"))  # type: ignore[arg-type]
        return _sample_meal("Half Salmon Plate"), serialized_history

    monkeypatch.setattr("app.telegram.features.meals.refine_meal", fake_refine)
    monkeypatch.setattr(
        "app.telegram.features.meals.get_today_meal_context",
        AsyncMock(return_value=None),
    )

    tg_file = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(jpeg_bytes)))
    photo_update = make_update(
        user_id=100,
        photo=[SimpleNamespace(get_file=AsyncMock(return_value=tg_file))],
        caption="Lunch",
        message_id=11,
        reply_html=AsyncMock(return_value=SimpleNamespace(message_id=501)),
    )
    ctx = make_context(
        bot=SimpleNamespace(edit_message_text=AsyncMock()),
        settings=settings,
        db=db,
        gh_client=SimpleNamespace(),
        i18n=i18n,
    )

    await handle_photo(photo_update, ctx)

    active_draft = await db.get_active_meal_draft(100)
    assert active_draft is not None

    await handle_text(make_update("only ate half", user_id=100, message_id=12), ctx)

    assert len(captured_previous_history) == 1
    assert captured_previous_history[0] is not None
    restored = ModelMessagesTypeAdapter.validate_json(captured_previous_history[0].encode("utf-8"))
    first_req = restored[0]
    assert isinstance(first_req, ModelRequest)
    first_part = first_req.parts[0]
    assert isinstance(first_part, UserPromptPart)
    assert any(isinstance(item, BinaryContent) for item in first_part.content)


@pytest.mark.asyncio
async def test_save_and_cancel_delete_meal_drafts_and_on_delete_set_null_preserves_undo(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    db: Database,
    i18n: I18nService,
) -> None:
    """save/cancel delete meal_drafts immediately; ON DELETE SET NULL keeps logged_entries undoable."""
    gh_client = SimpleNamespace(
        create_nutrition_log=AsyncMock(
            return_value="users/me/dataTypes/nutrition-log/dataPoints/dp-1"
        ),
        create_hydration_log=AsyncMock(
            return_value="users/me/dataTypes/hydration-log/dataPoints/dp-2"
        ),
        batch_delete=AsyncMock(),
    )
    monkeypatch.setattr(
        "app.telegram.features.meal_callbacks.get_today_meal_context",
        AsyncMock(return_value=None),
    )
    ctx = make_context(settings=settings, db=db, gh_client=gh_client, i18n=i18n)

    # Cancel immediately deletes the draft row
    d_cancel = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json=_sample_meal("To Cancel").model_dump_json(),
        message_history_json="[]",
    )
    await handle_callback_query(make_callback_update(f"cancel:{d_cancel.id}", user_id=100), ctx)
    assert await db.get_meal_draft(d_cancel.id) is None

    # Save immediately deletes the draft row and leaves logged_entries with draft_id=NULL
    d_save = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json=_sample_meal("To Save", with_hydration=True).model_dump_json(),
        message_history_json="[]",
    )
    save_edit = AsyncMock()
    await handle_callback_query(
        make_callback_update(f"save:{d_save.id}", user_id=100, edit_message_text=save_edit),
        ctx,
    )
    assert await db.get_meal_draft(d_save.id) is None

    undo_cb = save_edit.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    entry_ids = [int(x) for x in undo_cb.split(":", 1)[1].split(",")]
    assert len(entry_ids) == 2
    for eid in entry_ids:
        rec = await db.get_logged_entry(eid)
        assert rec is not None
        assert rec.draft_id is None

    # Undo deletes Google Health entries and deletes logged_entries rows immediately
    undo_edit = AsyncMock()
    await handle_callback_query(
        make_callback_update(undo_cb, user_id=100, edit_message_text=undo_edit),
        ctx,
    )
    assert gh_client.batch_delete.await_count == 2
    for eid in entry_ids:
        assert await db.get_logged_entry(eid) is None
    undo_edit.assert_awaited_once_with(text=i18n.msg("callbacks.undo_success"))


async def _create_draft(
    db: Database,
    *,
    message_history_json: str = "[]",
    expire_previous: bool = False,
    ttl_minutes: int | None = None,
    status: str | None = None,
) -> int:
    draft = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json=message_history_json,
        expire_previous=expire_previous,
    )
    if ttl_minutes is not None or status is not None:
        await db.update_meal_draft(draft.id, ttl_minutes=ttl_minutes, status=status)
    return draft.id


@pytest.mark.asyncio
async def test_periodic_cleanup_purges_expired_and_legacy_drafts_respecting_protection(
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """periodic_cleanup_job purges expired/legacy drafts while keeping active and protected rows."""
    settings = make_test_settings(tmp_path, undo_retention_days=7)
    db = await make_db(tmp_path)
    now = datetime.now(UTC)

    d_exp = await _create_draft(db, expire_previous=True, ttl_minutes=-1)
    d_prot = await _create_draft(db, ttl_minutes=-1)
    d_active = await _create_draft(db)
    d_leg_saved = await _create_draft(db, message_history_json="", status="saved")
    d_leg_cancelled = await _create_draft(db, message_history_json="", status="cancelled")
    d_leg_expired = await _create_draft(db, message_history_json="", status="expired")

    retry_queue = RetryQueueService()
    retry_queue._tasks["t-prot"] = RetryTask(
        task_id="t-prot",
        telegram_user_id=100,
        chat_id=100,
        task_label="meal_refine",
        original_message_id=None,
        operation=None,
        draft_id=d_prot,
        status=RetryTaskStatus.AWAITING_MANUAL,
        updated_at=now,
    )
    await periodic_cleanup_job(
        make_context(
            bot=SimpleNamespace(), settings=settings, db=db, i18n=i18n, retry_queue=retry_queue
        )
    )

    for purged_id in (d_exp, d_leg_saved, d_leg_cancelled, d_leg_expired):
        assert await db.get_meal_draft(purged_id) is None
    assert await db.get_meal_draft(d_prot) is not None
    assert await db.get_meal_draft(d_active) is not None


@pytest.mark.asyncio
async def test_periodic_cleanup_purges_aged_logged_entries_and_drops_undone_column(
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """periodic_cleanup_job purges logged_entries older than retention and omits legacy undone col."""
    settings = make_test_settings(tmp_path, undo_retention_days=7)
    db = await make_db(tmp_path)
    now = datetime.now(UTC)

    e_fresh = await db.create_logged_entry(
        draft_id=None,
        telegram_user_id=100,
        data_type="nutrition-log",
        resource_names=["r-fresh"],
        summary_text="Fresh",
    )
    e_old = await db.create_logged_entry(
        draft_id=None,
        telegram_user_id=100,
        data_type="nutrition-log",
        resource_names=["r-old"],
        summary_text="Old",
    )
    async with db._connect() as conn:
        await conn.execute(
            "UPDATE logged_entries SET created_at = ? WHERE id = ?",
            ((now - timedelta(days=2)).isoformat(), e_fresh.id),
        )
        await conn.execute(
            "UPDATE logged_entries SET created_at = ? WHERE id = ?",
            ((now - timedelta(days=8)).isoformat(), e_old.id),
        )
        await conn.commit()

    await periodic_cleanup_job(
        make_context(
            bot=SimpleNamespace(),
            settings=settings,
            db=db,
            i18n=i18n,
            retry_queue=RetryQueueService(),
        )
    )
    assert await db.get_logged_entry(e_fresh.id) is not None
    assert await db.get_logged_entry(e_old.id) is None
    async with db._connect() as conn:
        logged_cols = {
            str(r["name"])
            for r in await (await conn.execute("PRAGMA table_info(logged_entries)")).fetchall()
        }
    assert "undone" not in logged_cols


@pytest.mark.asyncio
async def test_periodic_cleanup_purges_aged_invites_and_expired_oauth_states(
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """periodic_cleanup_job purges invites older than 30 days and expired oauth_states."""
    settings = make_test_settings(tmp_path, undo_retention_days=7)
    db = await make_db(tmp_path)
    now = datetime.now(UTC)

    _, inv_valid = await db.create_invite_token(created_by=100, label="valid", ttl_days=7)
    _, inv_exp_recent = await db.create_invite_token(created_by=100, label="exp-recent", ttl_days=7)
    _, inv_exp_old = await db.create_invite_token(created_by=100, label="exp-old", ttl_days=7)
    _, inv_used_recent = await db.create_invite_token(
        created_by=100, label="used-recent", ttl_days=7
    )
    _, inv_used_old = await db.create_invite_token(created_by=100, label="used-old", ttl_days=7)
    await db.save_oauth_state("state-valid", 100, ttl_minutes=15)
    await db.save_oauth_state("state-expired", 100, ttl_minutes=15)

    async with db._connect() as conn:
        for inv, days in ((inv_exp_recent, 10), (inv_exp_old, 31)):
            await conn.execute(
                "UPDATE invite_tokens SET expires_at = ? WHERE token_hash = ?",
                ((now - timedelta(days=days)).isoformat(), inv.token_hash),
            )
        for inv, uid, days in ((inv_used_recent, 999, 10), (inv_used_old, 998, 31)):
            await conn.execute(
                "UPDATE invite_tokens SET used_by = ?, used_at = ? WHERE token_hash = ?",
                (uid, (now - timedelta(days=days)).isoformat(), inv.token_hash),
            )
        await conn.execute(
            "UPDATE oauth_states SET expires_at = ? WHERE state = ?",
            ((now - timedelta(minutes=5)).isoformat(), hash_oauth_state("state-expired")),
        )
        await conn.commit()

    await periodic_cleanup_job(
        make_context(
            bot=SimpleNamespace(),
            settings=settings,
            db=db,
            i18n=i18n,
            retry_queue=RetryQueueService(),
        )
    )
    async with db._connect() as conn:
        inv_hashes = {
            str(r["token_hash"])
            for r in await (await conn.execute("SELECT token_hash FROM invite_tokens")).fetchall()
        }
        states = {
            str(r["state"])
            for r in await (await conn.execute("SELECT state FROM oauth_states")).fetchall()
        }
    assert inv_hashes == {
        inv_valid.token_hash,
        inv_exp_recent.token_hash,
        inv_used_recent.token_hash,
    }
    assert states == {hash_oauth_state("state-valid")}


@pytest.mark.asyncio
async def test_undo_callback_returns_undo_expired_on_missing_or_idor(
    settings: Settings,
    db: Database,
    i18n: I18nService,
) -> None:
    """Undo returns callbacks.undo_expired for missing IDs and cross-user IDOR attempts."""
    tok, _ = await db.create_invite_token(created_by=100)
    await db.redeem_invite_token(tok, telegram_user_id=202)
    gh_client = SimpleNamespace(batch_delete=AsyncMock())
    ctx = make_context(settings=settings, db=db, gh_client=gh_client, i18n=i18n)

    u_missing = make_callback_update("undo:99999", user_id=100)
    await handle_callback_query(u_missing, ctx)
    u_missing.callback_query.edit_message_text.assert_awaited_once_with(
        text=i18n.msg("callbacks.undo_expired")
    )
    gh_client.batch_delete.assert_not_awaited()

    victim = await db.create_logged_entry(
        draft_id=None,
        telegram_user_id=100,
        data_type="nutrition-log",
        resource_names=["r-victim"],
        summary_text="Victim",
    )
    u_idor = make_callback_update(f"undo:{victim.id}", user_id=202)
    await handle_callback_query(u_idor, ctx)
    u_idor.callback_query.edit_message_text.assert_awaited_once_with(
        text=i18n.msg("callbacks.undo_expired")
    )
    assert await db.get_logged_entry(victim.id) is not None
    gh_client.batch_delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_undo_callback_recovers_partial_failure_and_rejects_second_click(
    settings: Settings,
    db: Database,
    i18n: I18nService,
) -> None:
    """Multi-entry Undo recovers from partial API failure and treats a second click as expired."""
    gh_client = SimpleNamespace(
        batch_delete=AsyncMock(side_effect=[{}, GoogleHealthAPIError(500, "temporary error"), {}])
    )
    ctx = make_context(settings=settings, db=db, gh_client=gh_client, i18n=i18n)

    e_nut = await db.create_logged_entry(
        draft_id=None,
        telegram_user_id=100,
        data_type="nutrition-log",
        resource_names=["r-nut"],
        summary_text="Meal",
    )
    e_hyd = await db.create_logged_entry(
        draft_id=None,
        telegram_user_id=100,
        data_type="hydration-log",
        resource_names=["r-hyd"],
        summary_text="Water",
    )
    u_partial = make_callback_update(f"undo:{e_nut.id},{e_hyd.id}", user_id=100)
    await handle_callback_query(u_partial, ctx)
    u_partial.callback_query.message.reply_text.assert_awaited_once_with(
        i18n.msg("callbacks.undo_failed")
    )
    assert await db.get_logged_entry(e_nut.id) is None
    assert await db.get_logged_entry(e_hyd.id) is not None

    u_retry = make_callback_update(f"undo:{e_nut.id},{e_hyd.id}", user_id=100)
    await handle_callback_query(u_retry, ctx)
    u_retry.callback_query.edit_message_text.assert_awaited_once_with(
        text=i18n.msg("callbacks.undo_success")
    )
    assert await db.get_logged_entry(e_hyd.id) is None

    calls_before = gh_client.batch_delete.await_count
    u_again = make_callback_update(f"undo:{e_nut.id},{e_hyd.id}", user_id=100, message_id=21)
    await handle_callback_query(u_again, ctx)
    u_again.callback_query.edit_message_text.assert_awaited_once_with(
        text=i18n.msg("callbacks.undo_expired")
    )
    assert gh_client.batch_delete.await_count == calls_before


def test_settings_undo_retention_days_bounds_and_i18n_key() -> None:
    """Validate Settings.undo_retention_days defaults/bounds and callbacks.undo_expired in messages.json."""
    default_cfg = make_test_settings()
    assert default_cfg.undo_retention_days == 7
    assert make_test_settings(undo_retention_days=1).undo_retention_days == 1
    assert make_test_settings(undo_retention_days=90).undo_retention_days == 90

    for bad_val in (0, 91):
        with pytest.raises(ValidationError):
            make_test_settings(undo_retention_days=bad_val)

    messages = json.loads((TEMPLATES_DIR / "messages.json").read_text(encoding="utf-8"))
    assert "callbacks.undo_expired" in messages
    assert isinstance(messages["callbacks.undo_expired"], str)
    assert messages["callbacks.undo_expired"].strip()


@pytest.mark.asyncio
async def test_consume_oauth_state_is_atomic_under_concurrency(db: Database) -> None:
    """Only one concurrent consumer succeeds for the same one-time OAuth state."""
    import asyncio

    await db.save_oauth_state("one-time-state-token-xyz", 100, ttl_minutes=15)

    results = await asyncio.gather(
        db.consume_oauth_state("one-time-state-token-xyz"),
        db.consume_oauth_state("one-time-state-token-xyz"),
        db.consume_oauth_state("one-time-state-token-xyz"),
    )
    assert results.count(100) == 1
    assert results.count(None) == 2


@pytest.mark.asyncio
async def test_protected_draft_ids_protects_expired_status_drafts(db: Database) -> None:
    """protected_draft_ids prevents purging drafts even when transitioned to status='expired'."""
    first = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="[]",
    )
    # Explicitly expiring the previous draft marks the first draft status='expired'.
    second = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="[]",
        expire_previous=True,
    )
    assert (await db.get_meal_draft(first.id)).status == "expired"  # type: ignore[union-attr]

    await db.run_periodic_cleanup(protected_draft_ids={first.id})
    assert await db.get_meal_draft(first.id) is not None
    assert await db.get_meal_draft(second.id) is not None

    await db.run_periodic_cleanup(protected_draft_ids=set())
    assert await db.get_meal_draft(first.id) is None


@pytest.mark.asyncio
async def test_database_check_health_returns_true(db: Database) -> None:
    """check_health() verifies live SQLite connectivity without mutating state."""
    assert await db.check_health() is True


@pytest.mark.asyncio
async def test_cleanup_stats_counts_deleted_pending_announcements(db: Database) -> None:
    """run_periodic_cleanup() reports the count of purged stale pending_announcements rows."""
    now = datetime.now(UTC)
    stale_ts = (now - timedelta(days=8)).isoformat()
    fresh_ts = (now - timedelta(days=1)).isoformat()
    async with db._connect() as conn:
        await conn.execute(
            """
            INSERT INTO pending_announcements (telegram_user_id, message_text, deliver_after, created_at)
            VALUES (?, ?, ?, ?), (?, ?, ?, ?)
            """,
            (100, "stale", stale_ts, stale_ts, 100, "fresh", fresh_ts, fresh_ts),
        )
        await conn.commit()

    stats = await db.run_periodic_cleanup()
    assert stats.deleted_pending_announcements == 1
    assert await db.count_pending_announcements() == 1


@pytest.mark.asyncio
async def test_multiple_meal_drafts_remain_active_and_saveable_for_24h(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Consecutive meal previews stay active for 24h without expiring earlier drafts."""
    settings = make_test_settings(tmp_path)
    db = await make_db(tmp_path, with_llm=True)
    view = i18n.for_user("en-US", language_name="English", iana_timezone="UTC")
    gh_client = SimpleNamespace(
        create_nutrition_log=AsyncMock(
            return_value="users/me/dataTypes/nutrition-log/dataPoints/dp-24h-1"
        ),
        create_hydration_log=AsyncMock(),
        batch_delete=AsyncMock(),
    )
    monkeypatch.setattr(
        "app.telegram.features.meal_callbacks.get_today_meal_context",
        AsyncMock(return_value=None),
    )
    ctx = make_context(
        bot=SimpleNamespace(),
        settings=settings,
        db=db,
        gh_client=gh_client,
        i18n=i18n,
    )

    u1 = make_update(
        user_id=100,
        message_id=10,
        reply_html=AsyncMock(return_value=SimpleNamespace(message_id=501)),
    )
    u2 = make_update(
        user_id=100,
        message_id=11,
        reply_html=AsyncMock(return_value=SimpleNamespace(message_id=502)),
    )
    await send_new_draft_preview(
        update=u1,
        context=ctx,
        settings=settings,
        db=db,
        i18n=view,
        analysis=_sample_meal("Breakfast"),
        history_json="[]",
    )
    await send_new_draft_preview(
        update=u2,
        context=ctx,
        settings=settings,
        db=db,
        i18n=view,
        analysis=_sample_meal("Lunch"),
        history_json="[]",
    )

    async with db._connect() as conn:
        rows = await (await conn.execute("SELECT id FROM meal_drafts ORDER BY id ASC")).fetchall()
    assert len(rows) == 2
    d1_id, d2_id = int(rows[0]["id"]), int(rows[1]["id"])

    now = datetime.now(UTC)
    d1 = await db.get_meal_draft(d1_id)
    d2 = await db.get_meal_draft(d2_id)
    assert d1 is not None and d1.status == "active" and d1.expires_at > now + timedelta(hours=23)
    assert d2 is not None and d2.status == "active" and d2.expires_at > now + timedelta(hours=23)

    # Simulate draft 1 sitting open for 20 hours (still within 24h TTL).
    async with db._connect() as conn:
        await conn.execute(
            "UPDATE meal_drafts SET created_at = ?, updated_at = ?, expires_at = ? WHERE id = ?",
            (
                (now - timedelta(hours=20)).isoformat(),
                (now - timedelta(hours=20)).isoformat(),
                (now + timedelta(hours=4)).isoformat(),
                d1_id,
            ),
        )
        await conn.commit()

    await periodic_cleanup_job(ctx)
    assert await db.get_meal_draft(d1_id) is not None
    assert await db.get_meal_draft(d2_id) is not None

    await handle_callback_query(make_callback_update(f"save:{d1_id}", user_id=100), ctx)
    assert await db.get_meal_draft(d1_id) is None
    d2_remaining = await db.get_meal_draft(d2_id)
    assert d2_remaining is not None and d2_remaining.status == "active"

    async with db._connect() as conn:
        await conn.execute(
            "UPDATE meal_drafts SET expires_at = ? WHERE id = ?",
            ((now - timedelta(minutes=1)).isoformat(), d2_id),
        )
        await conn.commit()

    await periodic_cleanup_job(ctx)
    assert await db.get_meal_draft(d2_id) is None


@pytest.mark.asyncio
async def test_stale_draft_skips_auto_refine_but_allows_reply_to_preview(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Free-form text bypasses drafts older than auto-refine window, while reply still refines."""
    settings = make_test_settings(tmp_path)
    db = await make_db(tmp_path, with_llm=True)
    now = datetime.now(UTC)

    draft = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json=_sample_meal("Delayed Lunch").model_dump_json(),
        message_history_json="[]",
        ttl_minutes=settings.draft_ttl_minutes,
    )
    await db.update_meal_draft(draft.id, preview_message_id=501)
    async with db._connect() as conn:
        await conn.execute(
            "UPDATE meal_drafts SET updated_at = ?, expires_at = ? WHERE id = ?",
            (
                (now - timedelta(hours=2)).isoformat(),
                (now + timedelta(hours=22)).isoformat(),
                draft.id,
            ),
        )
        await conn.commit()

    refine_mock = AsyncMock(return_value=(_sample_meal("Half Delayed Lunch"), "[]"))
    classify_mock = AsyncMock(return_value=IntentRoute(intent=IntentKind.COACH_CHAT))
    coach_mock = AsyncMock(return_value="Coach answer")
    monkeypatch.setattr("app.telegram.features.meals.refine_meal", refine_mock)
    monkeypatch.setattr("app.telegram.handlers.classify_intent", classify_mock)
    monkeypatch.setattr("app.telegram.handlers.run_coach_chat", coach_mock)
    monkeypatch.setattr(
        "app.telegram.features.meals.get_today_meal_context",
        AsyncMock(return_value=None),
    )

    ctx = make_context(
        bot=SimpleNamespace(edit_message_text=AsyncMock(return_value=True)),
        settings=settings,
        db=db,
        gh_client=SimpleNamespace(),
        i18n=i18n,
    )

    await handle_text(make_update("How was my sleep?", user_id=100, message_id=20), ctx)
    refine_mock.assert_not_awaited()
    classify_mock.assert_awaited_once()
    coach_mock.assert_awaited_once()

    await handle_text(
        make_update(
            "only ate half",
            user_id=100,
            message_id=21,
            reply_to_message=SimpleNamespace(message_id=501),
        ),
        ctx,
    )
    refine_mock.assert_awaited_once()
    classify_mock.assert_awaited_once()
    refreshed = await db.get_meal_draft(draft.id)
    assert refreshed is not None and refreshed.expires_at > now + timedelta(hours=23)


@pytest.mark.asyncio
async def test_reply_to_older_preview_targets_exact_draft_and_isolates_users(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Replying to an older preview refines that exact draft and enforces user/chat isolation."""
    settings = make_test_settings(tmp_path)
    db = await make_db(tmp_path, with_llm=True)
    now = datetime.now(UTC)

    d1 = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json=_sample_meal("Older Breakfast").model_dump_json(),
        message_history_json="[]",
        ttl_minutes=settings.draft_ttl_minutes,
    )
    await db.update_meal_draft(d1.id, preview_message_id=501)
    async with db._connect() as conn:
        await conn.execute(
            "UPDATE meal_drafts SET updated_at = ?, expires_at = ? WHERE id = ?",
            (
                (now - timedelta(hours=2)).isoformat(),
                (now + timedelta(hours=22)).isoformat(),
                d1.id,
            ),
        )
        await conn.commit()

    d2 = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json=_sample_meal("Recent Lunch").model_dump_json(),
        message_history_json="[]",
        ttl_minutes=settings.draft_ttl_minutes,
    )
    await db.update_meal_draft(d2.id, preview_message_id=510)

    captured_titles: list[str] = []

    async def fake_refine(*_args: object, **kwargs: object) -> tuple[MealAnalysisResult, str]:
        current = kwargs["current_draft"]
        assert isinstance(current, MealAnalysisResult)
        captured_titles.append(current.summary_title)
        return _sample_meal("Adjusted Breakfast"), "[]"

    monkeypatch.setattr("app.telegram.features.meals.refine_meal", fake_refine)
    monkeypatch.setattr(
        "app.telegram.features.meals.get_today_meal_context",
        AsyncMock(return_value=None),
    )

    ctx = make_context(
        bot=SimpleNamespace(edit_message_text=AsyncMock(return_value=True)),
        settings=settings,
        db=db,
        gh_client=SimpleNamespace(),
        i18n=i18n,
    )
    await handle_text(
        make_update(
            "actually half portion",
            user_id=100,
            message_id=30,
            reply_to_message=SimpleNamespace(message_id=501),
        ),
        ctx,
    )

    assert captured_titles == ["Older Breakfast"]
    d1_after = await db.get_meal_draft(d1.id)
    d2_after = await db.get_meal_draft(d2.id)
    assert d1_after is not None and (
        MealAnalysisResult.model_validate_json(d1_after.draft_json).summary_title
        == "Adjusted Breakfast"
    )
    assert d2_after is not None and (
        MealAnalysisResult.model_validate_json(d2_after.draft_json).summary_title == "Recent Lunch"
    )

    tok, _ = await db.create_invite_token(created_by=100)
    await db.redeem_invite_token(tok, telegram_user_id=202)
    assert await db.get_active_meal_draft_by_preview_message(202, 202, 501) is None
    assert await db.get_active_meal_draft_by_preview_message(100, 999, 501) is None


@pytest.mark.asyncio
async def test_get_active_meal_draft_respects_expires_at_and_max_age_minutes(db: Database) -> None:
    """get_active_meal_draft enforces both expires_at and optional max_age_minutes."""
    now = datetime.now(UTC)

    expired = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="[]",
    )
    async with db._connect() as conn:
        await conn.execute(
            "UPDATE meal_drafts SET updated_at = ?, expires_at = ? WHERE id = ?",
            (now.isoformat(), (now - timedelta(minutes=1)).isoformat(), expired.id),
        )
        await conn.commit()
    assert await db.get_active_meal_draft(100, max_age_minutes=30) is None

    stale = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="[]",
    )
    async with db._connect() as conn:
        await conn.execute(
            "UPDATE meal_drafts SET updated_at = ?, expires_at = ? WHERE id = ?",
            (
                (now - timedelta(minutes=31)).isoformat(),
                (now + timedelta(hours=20)).isoformat(),
                stale.id,
            ),
        )
        await conn.commit()

    assert await db.get_active_meal_draft(100, max_age_minutes=30) is None
    active_any_age = await db.get_active_meal_draft(100)
    assert active_any_age is not None and active_any_age.id == stale.id
