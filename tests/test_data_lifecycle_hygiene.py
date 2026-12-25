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

from app.ai.models import MealAnalysisResult
from app.db import Database, hash_oauth_state
from app.google_health.client import GoogleHealthAPIError
from app.i18n.service import TEMPLATES_DIR, I18nService
from app.telegram.callbacks import handle_callback_query
from app.telegram.features.admin import cmd_revoke
from app.telegram.features.meals import handle_photo
from app.telegram.handlers import handle_text
from app.telegram.jobs import cleanup_stale_media_job
from app.telegram.retry_queue import RetryQueueService, RetryTask, RetryTaskStatus
from tests.conftest import (
    TEST_FERNET_KEY,
    TEST_LLM_CONFIG,
    make_test_settings,
)
from tests.conftest import make_sample_meal as _sample_meal
from tests.conftest import make_test_jpeg_bytes as _make_jpeg_bytes


@pytest.mark.asyncio
async def test_handle_photo_writes_zero_media_cache_files_and_preserves_refine_image_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """handle_photo() writes 0 files to media_cache_dir while refine_meal() keeps BinaryContent."""
    settings = make_test_settings(tmp_path, database_path=tmp_path / "test.db")
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.save_user_llm_config(100, TEST_LLM_CONFIG)
    i18n = I18nService(settings.i18n_locales_dir)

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
    photo_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=100),
        effective_chat=SimpleNamespace(id=100),
        message=SimpleNamespace(
            photo=[SimpleNamespace(get_file=AsyncMock(return_value=tg_file))],
            caption="Lunch",
            message_id=11,
            chat=SimpleNamespace(send_action=AsyncMock()),
            reply_text=AsyncMock(),
            reply_html=AsyncMock(return_value=SimpleNamespace(message_id=501)),
        ),
    )
    bot = SimpleNamespace(edit_message_text=AsyncMock())
    ctx = SimpleNamespace(
        bot=bot,
        job_queue=None,
        bot_data={
            "settings": settings,
            "db": db,
            "gh_client": SimpleNamespace(),
            "i18n": i18n,
        },
    )

    await handle_photo(photo_update, ctx)
    assert not settings.media_cache_dir.exists()

    active_draft = await db.get_active_meal_draft(100)
    assert active_draft is not None
    assert active_draft.media_paths == []

    refine_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=100),
        effective_chat=SimpleNamespace(id=100),
        message=SimpleNamespace(
            text="only ate half",
            message_id=12,
            chat=SimpleNamespace(send_action=AsyncMock()),
            reply_text=AsyncMock(),
            reply_html=AsyncMock(),
        ),
    )
    await handle_text(refine_update, ctx)

    assert len(captured_previous_history) == 1
    assert captured_previous_history[0] is not None
    restored = ModelMessagesTypeAdapter.validate_json(captured_previous_history[0].encode("utf-8"))
    first_req = restored[0]
    assert isinstance(first_req, ModelRequest)
    first_part = first_req.parts[0]
    assert isinstance(first_part, UserPromptPart)
    assert any(isinstance(item, BinaryContent) for item in first_part.content)
    assert not settings.media_cache_dir.exists()


@pytest.mark.asyncio
async def test_legacy_media_cleanup_preserved_on_job_delete_data_and_revoke(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Residual legacy files in media_cache/ are still cleaned up by job, /delete_data, and /revoke."""
    settings = make_test_settings(tmp_path, database_path=tmp_path / "test.db")
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)

    t1, _ = await db.create_invite_token(created_by=100)
    await db.redeem_invite_token(t1, telegram_user_id=201)
    t2, _ = await db.create_invite_token(created_by=100)
    await db.redeem_invite_token(t2, telegram_user_id=202)
    i18n = I18nService(settings.i18n_locales_dir)

    # 1. Periodic job cleans legacy file referenced in an expired draft
    u100_dir = settings.media_cache_dir / "100"
    u100_dir.mkdir(parents=True, exist_ok=True)
    legacy_job_file = u100_dir / "legacy_job.jpg"
    legacy_job_file.write_bytes(b"legacy1")
    d_exp = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="[]",
        media_paths=[str(legacy_job_file)],
    )
    await db.update_meal_draft(d_exp.id, ttl_minutes=-1)
    await cleanup_stale_media_job(
        SimpleNamespace(
            bot=SimpleNamespace(),
            bot_data={"settings": settings, "db": db, "i18n": i18n},
        )
    )
    assert not legacy_job_file.exists()
    assert await db.get_meal_draft(d_exp.id) is None

    # 2. /delete_data wipes user's media_cache/<uid>/
    u201_dir = settings.media_cache_dir / "201"
    u201_dir.mkdir(parents=True, exist_ok=True)
    (u201_dir / "legacy_deldata.jpg").write_bytes(b"legacy2")
    monkeypatch.setattr(
        "app.telegram.features.account.revoke_google_token", AsyncMock(return_value=True)
    )
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=201),
            callback_query=SimpleNamespace(
                data="deldata:confirm",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            ),
        ),
        SimpleNamespace(
            bot=SimpleNamespace(delete_my_commands=AsyncMock()),
            bot_data={"settings": settings, "db": db, "i18n": i18n},
        ),
    )
    assert not u201_dir.exists()

    # 3. /revoke wipes target member's media_cache/<uid>/
    u202_dir = settings.media_cache_dir / "202"
    u202_dir.mkdir(parents=True, exist_ok=True)
    (u202_dir / "legacy_revoke.jpg").write_bytes(b"legacy3")
    await cmd_revoke(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(reply_html=AsyncMock(), reply_text=AsyncMock()),
        ),
        SimpleNamespace(
            bot=SimpleNamespace(delete_my_commands=AsyncMock()),
            bot_data={"settings": settings, "db": db, "i18n": i18n},
            args=["202"],
        ),
    )
    assert not u202_dir.exists()


@pytest.mark.asyncio
async def test_save_and_cancel_delete_meal_drafts_and_on_delete_set_null_preserves_undo(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """save/cancel delete meal_drafts immediately; ON DELETE SET NULL keeps logged_entries undoable."""
    settings = make_test_settings(tmp_path, database_path=tmp_path / "test.db")
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    i18n = I18nService(settings.i18n_locales_dir)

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
        "app.telegram.features.meals.get_today_meal_context",
        AsyncMock(return_value=None),
    )
    ctx = SimpleNamespace(
        bot_data={"settings": settings, "db": db, "gh_client": gh_client, "i18n": i18n}
    )

    # Cancel immediately deletes the draft row
    d_cancel = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json=_sample_meal("To Cancel").model_dump_json(),
        message_history_json="[]",
        media_paths=[],
    )
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data=f"cancel:{d_cancel.id}",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
                message=SimpleNamespace(reply_text=AsyncMock()),
            ),
        ),
        ctx,
    )
    assert await db.get_meal_draft(d_cancel.id) is None

    # Save immediately deletes the draft row and leaves logged_entries with draft_id=NULL
    d_save = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json=_sample_meal("To Save", with_hydration=True).model_dump_json(),
        message_history_json="[]",
        media_paths=[],
    )
    save_edit = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data=f"save:{d_save.id}",
                answer=AsyncMock(),
                edit_message_text=save_edit,
                message=SimpleNamespace(reply_text=AsyncMock()),
            ),
        ),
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
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data=undo_cb,
                answer=AsyncMock(),
                edit_message_text=undo_edit,
                message=SimpleNamespace(reply_text=AsyncMock()),
            ),
        ),
        ctx,
    )
    assert gh_client.batch_delete.await_count == 2
    for eid in entry_ids:
        assert await db.get_logged_entry(eid) is None
    undo_edit.assert_awaited_once_with(text=i18n.msg("callbacks.undo_success"))


@pytest.mark.asyncio
async def test_periodic_cleanup_purges_drafts_logged_entries_invites_and_oauth_states(
    tmp_path: Path,
) -> None:
    """cleanup_stale_media_job purges expired/legacy rows while respecting protected drafts and valid data."""
    settings = make_test_settings(
        tmp_path, database_path=tmp_path / "test.db", undo_retention_days=7
    )
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    i18n = I18nService(settings.i18n_locales_dir)

    now = datetime.now(UTC)

    # Drafts
    d_exp = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="[]",
        media_paths=[],
    )
    d_prot = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="[]",
        media_paths=[],
        expire_previous=False,
    )
    d_active = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="[]",
        media_paths=[],
        expire_previous=False,
    )
    d_leg_saved = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="",
        media_paths=[],
        expire_previous=False,
    )
    d_leg_cancelled = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="",
        media_paths=[],
        expire_previous=False,
    )
    d_leg_expired = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="",
        media_paths=[],
        expire_previous=False,
    )
    await db.update_meal_draft(d_exp.id, ttl_minutes=-1)
    await db.update_meal_draft(d_prot.id, ttl_minutes=-1)
    await db.update_meal_draft(d_leg_saved.id, status="saved")
    await db.update_meal_draft(d_leg_cancelled.id, status="cancelled")
    await db.update_meal_draft(d_leg_expired.id, status="expired")

    # Logged entries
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

    # Invite tokens
    _, inv_valid = await db.create_invite_token(created_by=100, label="valid", ttl_days=7)
    _, inv_exp_recent = await db.create_invite_token(created_by=100, label="exp-recent", ttl_days=7)
    _, inv_exp_old = await db.create_invite_token(created_by=100, label="exp-old", ttl_days=7)
    _, inv_used_recent = await db.create_invite_token(
        created_by=100, label="used-recent", ttl_days=7
    )
    _, inv_used_old = await db.create_invite_token(created_by=100, label="used-old", ttl_days=7)

    # OAuth states
    await db.save_oauth_state("state-valid", 100, ttl_minutes=15)
    await db.save_oauth_state("state-expired", 100, ttl_minutes=15)

    async with db._connect() as conn:  # noqa: SLF001
        await conn.execute(
            "UPDATE logged_entries SET created_at = ? WHERE id = ?",
            ((now - timedelta(days=2)).isoformat(), e_fresh.id),
        )
        await conn.execute(
            "UPDATE logged_entries SET created_at = ? WHERE id = ?",
            ((now - timedelta(days=8)).isoformat(), e_old.id),
        )
        await conn.execute(
            "UPDATE invite_tokens SET expires_at = ? WHERE token_hash = ?",
            ((now - timedelta(days=10)).isoformat(), inv_exp_recent.token_hash),
        )
        await conn.execute(
            "UPDATE invite_tokens SET expires_at = ? WHERE token_hash = ?",
            ((now - timedelta(days=31)).isoformat(), inv_exp_old.token_hash),
        )
        await conn.execute(
            "UPDATE invite_tokens SET used_by = 999, used_at = ? WHERE token_hash = ?",
            ((now - timedelta(days=10)).isoformat(), inv_used_recent.token_hash),
        )
        await conn.execute(
            "UPDATE invite_tokens SET used_by = 998, used_at = ? WHERE token_hash = ?",
            ((now - timedelta(days=31)).isoformat(), inv_used_old.token_hash),
        )
        await conn.execute(
            "UPDATE oauth_states SET expires_at = ? WHERE state = ?",
            ((now - timedelta(minutes=5)).isoformat(), hash_oauth_state("state-expired")),
        )
        await conn.commit()

    # Protect d_prot via RetryQueueService
    retry_queue = RetryQueueService()
    retry_queue._tasks["t-prot"] = RetryTask(  # noqa: SLF001
        task_id="t-prot",
        telegram_user_id=100,
        chat_id=100,
        task_label="meal_refine",
        original_message_id=None,
        operation=None,
        draft_id=d_prot.id,
        status=RetryTaskStatus.AWAITING_MANUAL,
        updated_at=now,
    )

    await cleanup_stale_media_job(
        SimpleNamespace(
            bot=SimpleNamespace(),
            bot_data={
                "settings": settings,
                "db": db,
                "i18n": i18n,
                "retry_queue": retry_queue,
            },
        )
    )

    # Draft assertions
    assert await db.get_meal_draft(d_exp.id) is None
    assert await db.get_meal_draft(d_leg_saved.id) is None
    assert await db.get_meal_draft(d_leg_cancelled.id) is None
    assert await db.get_meal_draft(d_leg_expired.id) is None
    assert await db.get_meal_draft(d_prot.id) is not None
    assert await db.get_meal_draft(d_active.id) is not None

    # Logged entries assertions
    assert await db.get_logged_entry(e_fresh.id) is not None
    assert await db.get_logged_entry(e_old.id) is None

    # Invite tokens, OAuth states & schema assertions
    async with db._connect() as conn:  # noqa: SLF001
        logged_cols = {
            str(r["name"])
            for r in await (await conn.execute("PRAGMA table_info(logged_entries)")).fetchall()
        }
        inv_hashes = {
            str(r["token_hash"])
            for r in await (await conn.execute("SELECT token_hash FROM invite_tokens")).fetchall()
        }
        states = {
            str(r["state"])
            for r in await (await conn.execute("SELECT state FROM oauth_states")).fetchall()
        }

    assert "undone" not in logged_cols

    assert inv_hashes == {
        inv_valid.token_hash,
        inv_exp_recent.token_hash,
        inv_used_recent.token_hash,
    }
    assert states == {hash_oauth_state("state-valid")}


@pytest.mark.asyncio
async def test_undo_callback_returns_undo_expired_on_missing_undone_or_idor_and_recovers_partial_failure(
    tmp_path: Path,
) -> None:
    """Undo returns callbacks.undo_expired when 0 entries deleted and recovers cleanly from partial API failure."""
    settings = make_test_settings(tmp_path, database_path=tmp_path / "test.db")
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    tok, _ = await db.create_invite_token(created_by=100)
    await db.redeem_invite_token(tok, telegram_user_id=202)
    i18n = I18nService(settings.i18n_locales_dir)

    gh_client = SimpleNamespace(
        batch_delete=AsyncMock(
            side_effect=[
                {},  # first entry succeeds
                GoogleHealthAPIError(500, "temporary error"),  # second entry fails
                {},  # retry succeeds for second entry
                {},  # second meal undo succeeds
            ]
        )
    )
    ctx = SimpleNamespace(
        bot_data={"settings": settings, "db": db, "gh_client": gh_client, "i18n": i18n}
    )

    # 1. Missing/purged ID -> undo_expired
    q_missing = SimpleNamespace(
        data="undo:99999",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    await handle_callback_query(
        SimpleNamespace(effective_user=SimpleNamespace(id=100), callback_query=q_missing),
        ctx,
    )
    q_missing.edit_message_text.assert_awaited_once_with(text=i18n.msg("callbacks.undo_expired"))
    gh_client.batch_delete.assert_not_awaited()

    # 2. Cross-user IDOR -> undo_expired, victim row untouched
    victim = await db.create_logged_entry(
        draft_id=None,
        telegram_user_id=100,
        data_type="nutrition-log",
        resource_names=["r-victim"],
        summary_text="Victim",
    )
    q_idor = SimpleNamespace(
        data=f"undo:{victim.id}",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    await handle_callback_query(
        SimpleNamespace(effective_user=SimpleNamespace(id=202), callback_query=q_idor),
        ctx,
    )
    q_idor.edit_message_text.assert_awaited_once_with(text=i18n.msg("callbacks.undo_expired"))
    assert await db.get_logged_entry(victim.id) is not None
    gh_client.batch_delete.assert_not_awaited()

    # 3. Partial failure recovery on multi-entry Undo (nutrition + hydration)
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
    q_partial = SimpleNamespace(
        data=f"undo:{e_nut.id},{e_hyd.id}",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    await handle_callback_query(
        SimpleNamespace(effective_user=SimpleNamespace(id=100), callback_query=q_partial),
        ctx,
    )
    q_partial.message.reply_text.assert_awaited_once_with(i18n.msg("callbacks.undo_failed"))
    assert await db.get_logged_entry(e_nut.id) is None
    assert await db.get_logged_entry(e_hyd.id) is not None

    # Retry succeeds for remaining e_hyd and reports undo_success
    q_retry = SimpleNamespace(
        data=f"undo:{e_nut.id},{e_hyd.id}",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    await handle_callback_query(
        SimpleNamespace(effective_user=SimpleNamespace(id=100), callback_query=q_retry),
        ctx,
    )
    q_retry.edit_message_text.assert_awaited_once_with(text=i18n.msg("callbacks.undo_success"))
    assert await db.get_logged_entry(e_hyd.id) is None

    # Second click after full undo -> undo_expired, no extra batch_delete call
    calls_before = gh_client.batch_delete.await_count
    q_again = SimpleNamespace(
        data=f"undo:{e_nut.id},{e_hyd.id}",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    await handle_callback_query(
        SimpleNamespace(effective_user=SimpleNamespace(id=100), callback_query=q_again),
        ctx,
    )
    q_again.edit_message_text.assert_awaited_once_with(text=i18n.msg("callbacks.undo_expired"))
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
async def test_consume_oauth_state_is_atomic_under_concurrency(tmp_path: Path) -> None:
    """Only one concurrent consumer succeeds for the same one-time OAuth state."""
    import asyncio

    db = Database(tmp_path / "oauth_atomic.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.save_oauth_state("one-time-state-token-xyz", 100, ttl_minutes=15)

    results = await asyncio.gather(
        db.consume_oauth_state("one-time-state-token-xyz"),
        db.consume_oauth_state("one-time-state-token-xyz"),
        db.consume_oauth_state("one-time-state-token-xyz"),
    )
    assert results.count(100) == 1
    assert results.count(None) == 2


@pytest.mark.asyncio
async def test_protected_draft_ids_protects_expired_status_drafts(tmp_path: Path) -> None:
    """protected_draft_ids prevents purging drafts even when transitioned to status='expired'."""
    db = Database(tmp_path / "protect_expired.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)

    first = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="[]",
        media_paths=[],
    )
    # Creating a second draft marks the first draft status='expired'.
    second = await db.create_meal_draft(
        telegram_user_id=100,
        chat_id=100,
        granularity_mode="grouped",
        draft_json="{}",
        message_history_json="[]",
        media_paths=[],
    )
    assert (await db.get_meal_draft(first.id)).status == "expired"  # type: ignore[union-attr]

    await db.run_periodic_cleanup(protected_draft_ids={first.id})
    assert await db.get_meal_draft(first.id) is not None
    assert await db.get_meal_draft(second.id) is not None

    await db.run_periodic_cleanup(protected_draft_ids=set())
    assert await db.get_meal_draft(first.id) is None


@pytest.mark.asyncio
async def test_database_check_health_returns_true(tmp_path: Path) -> None:
    """check_health() verifies live SQLite connectivity without mutating state."""
    db = Database(tmp_path / "health.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    assert await db.check_health() is True


@pytest.mark.asyncio
async def test_cleanup_stats_counts_deleted_pending_announcements(tmp_path: Path) -> None:
    """run_periodic_cleanup() reports the count of purged stale pending_announcements rows."""
    db = Database(tmp_path / "pending_cleanup.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)

    now = datetime.now(UTC)
    stale_ts = (now - timedelta(days=8)).isoformat()
    fresh_ts = (now - timedelta(days=1)).isoformat()
    async with db._connect() as conn:  # noqa: SLF001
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
