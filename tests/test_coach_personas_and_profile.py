"""Tests for Coach personas, /profile separation, i18n hash invalidation, and multi-user command sync."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import aiosqlite
import pytest
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from app.ai.analyzer import analyze_new_meal, create_analyzer_agent, refine_meal
from app.ai.coach import CoachDeps, create_coach_agent, run_coach_chat
from app.ai.models import MealAnalysisResult, MealItem, MealType
from app.ai.personas import MAX_CUSTOM_PERSONA_CHARS, CoachBehaviorConfig, CoachPersona
from app.ai.prompts import build_analyzer_system_prompt, build_coach_system_prompt
from app.db import Database
from app.i18n.service import I18nService
from app.telegram.callbacks import handle_callback_query
from app.telegram.features.admin import cmd_revoke
from app.telegram.features.onboarding import resolve_user_i18n
from app.telegram.features.profile import cmd_profile
from app.telegram.handlers import cmd_cancel, handle_text
from app.telegram.state import CUSTOM_PERSONA_STATES_KEY
from tests.conftest import TEST_FERNET_KEY, TEST_LLM_CONFIG, make_test_settings


@pytest.mark.asyncio
async def test_idempotent_migration_on_preexisting_encrypted_database(tmp_path: Path) -> None:
    """Existing v0.2.0 encrypted SQLite DB upgrades cleanly with conservative OFF defaults."""
    settings = make_test_settings(tmp_path)
    db_path = settings.database_path
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Create a minimal v0.2.0 schema without new columns
    async with aiosqlite.connect(db_path) as conn:
        await conn.executescript(
            """
            CREATE TABLE users (
                telegram_user_id INTEGER PRIMARY KEY,
                role TEXT NOT NULL,
                username TEXT,
                display_name TEXT,
                language_code TEXT,
                language_name TEXT,
                iana_timezone TEXT,
                weekly_summary_enabled INTEGER NOT NULL DEFAULT 0,
                weekly_summary_day_of_week INTEGER,
                weekly_summary_hour INTEGER,
                weekly_summary_minute INTEGER,
                last_weekly_summary_key TEXT,
                privacy_accepted_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE invite_tokens (
                token_hash TEXT PRIMARY KEY,
                created_by INTEGER NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                expires_at TEXT NOT NULL,
                used_by INTEGER,
                used_at TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE user_llm_config (
                telegram_user_id INTEGER PRIMARY KEY,
                provider TEXT NOT NULL,
                api_key_encrypted TEXT NOT NULL,
                default_model TEXT NOT NULL,
                fast_model TEXT NOT NULL,
                coach_model TEXT NOT NULL,
                fallback_models_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE oauth_tokens (
                telegram_user_id INTEGER PRIMARY KEY,
                access_token TEXT NOT NULL,
                refresh_token TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                refresh_issued_at TEXT NOT NULL,
                scope TEXT NOT NULL,
                expiry_alert_sent INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE oauth_states (
                state TEXT PRIMARY KEY,
                telegram_user_id INTEGER NOT NULL,
                expires_at TEXT NOT NULL
            );
            CREATE TABLE meal_drafts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                preview_message_id INTEGER,
                status TEXT NOT NULL DEFAULT 'active',
                granularity_mode TEXT NOT NULL DEFAULT 'separated',
                draft_json TEXT NOT NULL,
                message_history_json TEXT,
                media_paths_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );
            CREATE TABLE logged_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                draft_id INTEGER,
                telegram_user_id INTEGER NOT NULL,
                data_type TEXT NOT NULL,
                resource_names_json TEXT NOT NULL,
                summary_text TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE user_profile (
                telegram_user_id INTEGER PRIMARY KEY,
                goal TEXT NOT NULL DEFAULT '',
                dietary_preferences TEXT NOT NULL DEFAULT '',
                restrictions TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE coach_messages (
                telegram_user_id INTEGER PRIMARY KEY,
                messages_json TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT NOT NULL
            );
            INSERT INTO users (telegram_user_id, role, language_code, iana_timezone, created_at, updated_at)
            VALUES (100, 'admin', 'en-US', 'UTC', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00');
            """
        )
        await conn.commit()

    db = Database(db_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.init()  # Second init must remain idempotent

    user = await db.get_user(100)
    assert user is not None
    assert user.last_announced_at is None
    assert user.coach_persona == "gentle_nutritionist"
    assert user.coach_custom_prompt is None
    assert user.coach_history_feedback_enabled is False
    assert user.coach_life_impact_enabled is False


def test_persona_prompt_modulation_and_immutable_guardrails() -> None:
    """Verify prompt modulation across all personas and untrusted delimiter wrapping for custom."""
    toxic_cfg = CoachBehaviorConfig(
        persona=CoachPersona.TOXIC_FRIEND,
        history_feedback_enabled=True,
        life_impact_enabled=True,
    )
    analyzer_prompt = build_analyzer_system_prompt("pt-BR", coach_config=toxic_cfg)
    assert "Toxic Friend" in analyzer_prompt
    assert "Immutable Guardrails" in analyzer_prompt
    assert "7-Day Meal & Tip Memory (ENABLED)" in analyzer_prompt
    assert "HENI Life Impact (ENABLED)" in analyzer_prompt

    custom_cfg = CoachBehaviorConfig(
        persona=CoachPersona.CUSTOM,
        custom_prompt="Speak like a disciplined track coach.",
        life_impact_enabled=False,
    )
    coach_prompt = build_coach_system_prompt("en-US", coach_config=custom_cfg)
    assert "<custom_style_preference>" in coach_prompt
    assert "Speak like a disciplined track coach." in coach_prompt
    assert "Your Profile" in coach_prompt or "personal profile" in coach_prompt


@pytest.mark.asyncio
async def test_profile_coach_style_switching_custom_limit_cancel_and_lifecycle(
    tmp_path: Path,
) -> None:
    """Verify /profile Your Profile heading, persona switch resets chat, toggles preserve chat, and /profile clear preserves Coach Style."""
    settings = make_test_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.update_user_locale(
        100, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    await db.upsert_user_profile(100, goal="Reach 18% body fat")
    await db.save_coach_messages_json(100, json.dumps([{"kind": "request", "parts": []}]))

    i18n = I18nService(settings.i18n_locales_dir)
    ctx = SimpleNamespace(
        bot=SimpleNamespace(), bot_data={"settings": settings, "db": db, "i18n": i18n}
    )

    # 1. /profile shows "Your Profile" (not "Coach Profile") and Coach Style
    prof_reply = AsyncMock()
    await cmd_profile(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(reply_html=prof_reply, reply_text=AsyncMock()),
        ),
        SimpleNamespace(bot_data=ctx.bot_data, args=[]),
    )
    prof_html = prof_reply.await_args.args[0]
    assert "Your Profile" in prof_html
    assert "Coach Profile" not in prof_html
    assert "Gentle Nutritionist" in prof_html

    # 2. Toggling 7d memory or HENI does NOT clear coach_messages
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data="prof:toggle_history",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            ),
        ),
        ctx,
    )
    assert (await db.get_user(100)).coach_history_feedback_enabled is True  # type: ignore[union-attr]
    assert await db.get_coach_messages_json(100) is not None

    # 3. Switching persona DOES clear coach_messages
    switch_edit = AsyncMock()
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data="prof:persona:strategist_80_20",
                answer=AsyncMock(),
                edit_message_text=switch_edit,
            ),
        ),
        ctx,
    )
    assert (await db.get_user(100)).coach_persona == "strategist_80_20"  # type: ignore[union-attr]
    assert await db.get_coach_messages_json(100) is None
    assert "cleared" in switch_edit.await_args.kwargs["text"].lower()

    # 4. Custom persona enforces 300-char limit and supports /cancel
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data="prof:persona_custom",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            ),
        ),
        ctx,
    )
    assert 100 in ctx.bot_data[CUSTOM_PERSONA_STATES_KEY]

    too_long_reply = AsyncMock()
    await handle_text(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(
                text="x" * (MAX_CUSTOM_PERSONA_CHARS + 1),
                reply_html=too_long_reply,
                reply_text=AsyncMock(),
                chat=SimpleNamespace(send_action=AsyncMock()),
            ),
        ),
        ctx,
    )
    assert "301" in too_long_reply.await_args.args[0]
    assert 100 in ctx.bot_data[CUSTOM_PERSONA_STATES_KEY]

    cancel_reply = AsyncMock()
    await cmd_cancel(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(reply_text=cancel_reply),
        ),
        ctx,
    )
    assert 100 not in ctx.bot_data[CUSTOM_PERSONA_STATES_KEY]

    # 5. /profile clear clears user_profile ONLY, preserving Coach Style
    await cmd_profile(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(reply_html=AsyncMock(), reply_text=AsyncMock()),
        ),
        SimpleNamespace(bot_data=ctx.bot_data, args=["clear"]),
    )
    cleared_prof = await db.get_user_profile(100)
    assert cleared_prof is not None and cleared_prof.goal == ""
    assert (await db.get_user(100)).coach_persona == "strategist_80_20"  # type: ignore[union-attr]

    # 6. /revoke clears ephemeral custom_persona_states for target user
    tok, _ = await db.create_invite_token(created_by=100, label="m2")
    await db.redeem_invite_token(tok, telegram_user_id=200)
    ctx.bot_data[CUSTOM_PERSONA_STATES_KEY][200] = "profile"
    await cmd_revoke(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(reply_html=AsyncMock(), reply_text=AsyncMock()),
        ),
        SimpleNamespace(bot=SimpleNamespace(), bot_data=ctx.bot_data, args=["200"]),
    )
    assert 200 not in ctx.bot_data[CUSTOM_PERSONA_STATES_KEY]


@pytest.mark.asyncio
async def test_i18n_template_hash_invalidation_and_multi_user_command_sync(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Template edits invalidate cached locales via manifest.json and sync commands for ALL users."""
    locales_dir = tmp_path / "locales"
    i18n = I18nService(locales_dir)

    pt_catalogs = (
        {k: f"[pt-BR] {v}" for k, v in i18n._base_buttons.items()},  # noqa: SLF001
        {k: f"[pt-BR] {v}" for k, v in i18n._base_commands.items()},  # noqa: SLF001
        {k: f"[pt-BR] {v}" for k, v in i18n._base_messages.items()},  # noqa: SLF001
    )
    translator = AsyncMock(return_value=pt_catalogs)
    await i18n.ensure_locale(
        "pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        llm_config=TEST_LLM_CONFIG,
        translator=translator,
    )
    assert (locales_dir / "pt-BR" / "manifest.json").is_file()

    # Simulate stale cached manifest on disk (different commands hash) -> must invalidate cache
    import json

    manifest_path = locales_dir / "pt-BR" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["commands"] = "different-hash"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    i18n_edited = I18nService(locales_dir)
    assert not i18n_edited.has_cached_locale("pt-BR")

    # Multi-user command sync: user 1 triggers lazy translation, user 2 hits shared cache -> BOTH sync!
    settings = make_test_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.save_user_llm_config(100, TEST_LLM_CONFIG)
    await db.update_user_locale(
        100, language_code="pt-BR", language_name="Português (Brasil)", iana_timezone="UTC"
    )
    tok, _ = await db.create_invite_token(created_by=100, label="u2")
    await db.redeem_invite_token(tok, telegram_user_id=200)
    await db.update_user_locale(
        200, language_code="pt-BR", language_name="Português (Brasil)", iana_timezone="UTC"
    )

    i18n_fresh = I18nService(tmp_path / "locales_sync")
    monkeypatch.setattr(
        "app.i18n.service.translate_all_catalogs", AsyncMock(return_value=pt_catalogs)
    )
    bot = SimpleNamespace(set_my_commands=AsyncMock())
    ctx = SimpleNamespace(bot=bot, bot_data={"settings": settings, "db": db, "i18n": i18n_fresh})

    u1 = await db.get_user(100)
    u2 = await db.get_user(200)
    assert u1 is not None and u2 is not None

    await resolve_user_i18n(ctx, u1)
    await resolve_user_i18n(ctx, u2)
    # Both users synced once; second call for u1 skips redundant sync
    await resolve_user_i18n(ctx, u1)
    assert bot.set_my_commands.await_count == 2


@pytest.mark.asyncio
async def test_cancel_onboarding_custom_sends_welcome_and_profile_clears_dangling_states(
    tmp_path: Path,
) -> None:
    """/cancel during onboarding custom style sends /start welcome; /profile and callbacks clear stale states."""
    from app.telegram.announcements import ADMIN_ANNOUNCE_STATES_KEY

    settings = make_test_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.update_user_locale(
        100, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    i18n = I18nService(settings.i18n_locales_dir)
    ctx = SimpleNamespace(
        bot=SimpleNamespace(),
        bot_data={
            "settings": settings,
            "db": db,
            "i18n": i18n,
            CUSTOM_PERSONA_STATES_KEY: {100: "onboarding"},
            ADMIN_ANNOUNCE_STATES_KEY: {},
        },
    )

    cancel_text = AsyncMock()
    cancel_html = AsyncMock()
    await cmd_cancel(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(reply_text=cancel_text, reply_html=cancel_html),
        ),
        ctx,
    )
    cancel_text.assert_awaited_once_with(i18n.msg("coach_style.custom_cancelled"))
    cancel_html.assert_awaited_once()
    assert "Mini Health Coach is active!" in cancel_html.await_args.args[0]
    assert 100 not in ctx.bot_data[CUSTOM_PERSONA_STATES_KEY]

    # /profile clears dangling custom_persona_states and admin_announce_states
    ctx.bot_data[CUSTOM_PERSONA_STATES_KEY][100] = "profile"
    ctx.bot_data[ADMIN_ANNOUNCE_STATES_KEY][100] = True
    await cmd_profile(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            message=SimpleNamespace(reply_html=AsyncMock(), reply_text=AsyncMock()),
        ),
        SimpleNamespace(bot_data=ctx.bot_data, args=[]),
    )
    assert 100 not in ctx.bot_data[CUSTOM_PERSONA_STATES_KEY]
    assert 100 not in ctx.bot_data[ADMIN_ANNOUNCE_STATES_KEY]

    # Non-custom prof:* callback (e.g. prof:schedule) clears dangling custom_persona_states
    ctx.bot_data[CUSTOM_PERSONA_STATES_KEY][100] = "profile"
    await handle_callback_query(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data="prof:schedule",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            ),
        ),
        ctx,
    )
    assert 100 not in ctx.bot_data[CUSTOM_PERSONA_STATES_KEY]


def _meal_payload(
    now_iso: str,
    *,
    items: list[dict[str, object]],
    tip: str,
    hydration: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "summary_title": "Meal",
        "meal_type": "LUNCH",
        "consumed_at_iso": now_iso,
        "recommended_granularity": "grouped",
        "items": items,
        "hydration": hydration or [],
        "confidence_note": "",
        "coach_tip": tip,
        "life_impact_minutes": None,
    }


def _legacy_history(prompt_text: str) -> str:
    return ModelMessagesTypeAdapter.dump_json(
        [
            ModelRequest(
                parts=[
                    SystemPromptPart(content=prompt_text),
                    UserPromptPart(content="Hi"),
                ]
            ),
            ModelResponse(parts=[TextPart(content="ok")]),
        ]
    ).decode("utf-8")


def _assert_no_system_parts(messages: list[object]) -> None:
    for msg in messages:
        if isinstance(msg, ModelRequest):
            assert not any(isinstance(p, SystemPromptPart) for p in msg.parts)


def _active_instructions(
    seen_instructions: list[str | None], seen_messages: list[object]
) -> str | None:
    return seen_instructions[-1] or next(
        (
            m.instructions
            for m in reversed(seen_messages)
            if isinstance(m, ModelRequest) and m.instructions
        ),
        None,
    )


def test_meal_analysis_schema_requires_coach_tip_while_keeping_python_default() -> None:
    """Bug 1: JSON schema requires coach_tip without breaking Python defaults."""
    assert "coach_tip" in MealAnalysisResult.model_json_schema().get("required", [])
    built = MealAnalysisResult(summary_title="Water", consumed_at_iso="2026-12-22T12:00:00+00:00")
    assert built.coach_tip == ""
    prompt = build_analyzer_system_prompt(
        "pt-BR", coach_config=CoachBehaviorConfig(persona=CoachPersona.STRATEGIST_80_20)
    )
    assert "Mandatory Meal Coach Tip" in prompt


@pytest.mark.asyncio
async def test_analyzer_validator_retries_empty_coach_tip_and_skips_water(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Bug 1: empty coach_tip with items retries, warns when exhausted, and skips water."""
    now = datetime(2026, 12, 22, 12, 0, tzinfo=ZoneInfo("UTC"))
    food_items: list[dict[str, object]] = [
        {"name": "Eggs", "portion_description": "2 units", "calories_kcal": 150.0}
    ]

    async def _run_analyzer(
        tips: list[str],
        *,
        items: list[dict[str, object]],
        hydration: list[dict[str, object]] | None = None,
        persona: CoachPersona = CoachPersona.STRATEGIST_80_20,
    ) -> tuple[MealAnalysisResult, int]:
        calls = 0

        def respond(_messages: list[object], info: AgentInfo) -> ModelResponse:
            nonlocal calls
            calls += 1
            tip = tips[min(calls - 1, len(tips) - 1)]
            payload = _meal_payload(now.isoformat(), items=items, tip=tip, hydration=hydration)
            return ModelResponse(
                parts=[ToolCallPart(tool_name=info.output_tools[0].name, args=payload)]
            )

        agent = create_analyzer_agent(
            TEST_LLM_CONFIG, language="en-US", coach_config=CoachBehaviorConfig(persona=persona)
        )
        with agent.override(model=FunctionModel(respond)):
            result, _ = await analyze_new_meal(
                TEST_LLM_CONFIG,
                now_local=now,
                caption_or_text="meal",
                language="en-US",
                iana_timezone="UTC",
                agent=agent,
            )
        return result, calls

    res, calls = await _run_analyzer(["", "Pair with fiber."], items=food_items)
    assert calls == 2 and "fiber" in res.coach_tip

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.ai.analyzer"):
        fallback, calls = await _run_analyzer(
            ["  ", "  ", "  "], items=food_items, persona=CoachPersona.TOXIC_FRIEND
        )
    assert calls == 3 and fallback.items[0].name == "Eggs" and fallback.coach_tip.strip() == ""
    assert any("empty coach_tip" in rec.message for rec in caplog.records)

    water_res, calls = await _run_analyzer(
        [""], items=[], hydration=[{"beverage_name": "Water", "milliliters": 500.0}]
    )
    assert calls == 1 and water_res.coach_tip == ""


@pytest.mark.asyncio
async def test_dynamic_instructions_strip_legacy_system_prompts(tmp_path: Path) -> None:
    """Bug 2: refine_meal and run_coach_chat use fresh instructions and drop legacy SystemPromptPart."""
    seen_analyzer_msgs: list[object] = []
    seen_analyzer_inst: list[str | None] = []

    def inspect_analyzer(messages: list[object], info: AgentInfo) -> ModelResponse:
        seen_analyzer_msgs.extend(messages)
        seen_analyzer_inst.append(info.instructions)
        payload = _meal_payload(
            "2026-12-22T12:00:00+00:00",
            items=[{"name": "Chicken", "portion_description": "100g", "calories_kcal": 180.0}],
            tip="Solid protein choice.",
        )
        return ModelResponse(
            parts=[ToolCallPart(tool_name=info.output_tools[0].name, args=payload)]
        )

    draft = MealAnalysisResult(
        summary_title="Chicken",
        meal_type=MealType.LUNCH,
        consumed_at_iso="2026-12-22T12:00:00+00:00",
        items=[MealItem(name="Chicken", portion_description="150g", calories_kcal=250.0)],
    )
    new_cfg = CoachBehaviorConfig(persona=CoachPersona.TOXIC_FRIEND)
    analyzer = create_analyzer_agent(TEST_LLM_CONFIG, language="en-US", coach_config=new_cfg)
    with analyzer.override(model=FunctionModel(inspect_analyzer)):
        await refine_meal(
            TEST_LLM_CONFIG,
            now_local=datetime(2026, 12, 22, 12, 15, tzinfo=ZoneInfo("UTC")),
            previous_history_json=_legacy_history("Persona — Gentle Nutritionist (default): OLD"),
            current_draft=draft,
            refinement_text="only 100g",
            language="en-US",
            iana_timezone="UTC",
            coach_config=new_cfg,
            agent=analyzer,
        )

    _assert_no_system_parts(seen_analyzer_msgs)
    analyzer_inst = _active_instructions(seen_analyzer_inst, seen_analyzer_msgs)
    assert analyzer_inst is not None
    assert "Toxic Friend" in analyzer_inst and "Gentle Nutritionist" not in analyzer_inst

    settings = make_test_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.save_coach_messages_json(100, _legacy_history("OLD coach prompt without 7-day memory"))

    seen_coach_msgs: list[object] = []
    seen_coach_inst: list[str | None] = []

    def inspect_coach(messages: list[object], info: AgentInfo) -> ModelResponse:
        seen_coach_msgs.extend(messages)
        seen_coach_inst.append(info.instructions)
        return ModelResponse(parts=[TextPart(content="All set!")])

    gh_client = SimpleNamespace(
        for_user=lambda *_a: gh_client,
        daily_rollup=AsyncMock(return_value=[]),
        reconcile=AsyncMock(return_value=[]),
    )
    coach_cfg = CoachBehaviorConfig(
        persona=CoachPersona.GENTLE_NUTRITIONIST, history_feedback_enabled=True
    )
    deps = CoachDeps(
        settings=settings,
        llm_config=TEST_LLM_CONFIG,
        db=db,
        gh_client=gh_client,  # type: ignore[arg-type]
        telegram_user_id=100,
        language="en-US",
        tz=ZoneInfo("UTC"),
        coach_config=coach_cfg,
    )
    coach_agent = create_coach_agent(TEST_LLM_CONFIG, language="en-US", coach_config=coach_cfg)
    with coach_agent.override(model=FunctionModel(inspect_coach)):
        await run_coach_chat(deps, text="How is my week?", agent=coach_agent)

    _assert_no_system_parts(seen_coach_msgs)
    coach_inst = _active_instructions(seen_coach_inst, seen_coach_msgs)
    assert coach_inst is not None and "7-Day Meal & Tip Memory (ENABLED)" in coach_inst

    stored_after = await db.get_coach_messages_json(100)
    assert stored_after is not None
    _assert_no_system_parts(ModelMessagesTypeAdapter.validate_json(stored_after.encode("utf-8")))


@pytest.mark.asyncio
async def test_onboarding_custom_persona_state_uses_ttl_and_expires(tmp_path: Path) -> None:
    """onb:persona_custom stores a TTL-bounded ephemeral state swept by purge_expired_ephemeral_states."""
    from datetime import UTC, datetime, timedelta

    from telegram.ext import ApplicationHandlerStop

    from app.telegram.features.onboarding import handle_onboarding_callback
    from app.telegram.state import purge_expired_ephemeral_states

    settings = make_test_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.update_user_locale(
        100, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    i18n = I18nService(settings.i18n_locales_dir)
    bot_data: dict[str, object] = {"settings": settings, "db": db, "i18n": i18n}
    ctx = SimpleNamespace(bot=SimpleNamespace(), bot_data=bot_data)
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=100),
        effective_chat=SimpleNamespace(id=100, type="private"),
        callback_query=SimpleNamespace(
            data="onb:persona_custom",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        ),
    )
    with pytest.raises(ApplicationHandlerStop):
        await handle_onboarding_callback(update, ctx)

    entry = bot_data[CUSTOM_PERSONA_STATES_KEY][100]
    assert isinstance(entry, tuple) and len(entry) == 2
    assert entry[1] == "onboarding"
    # Simulate expiration
    bot_data[CUSTOM_PERSONA_STATES_KEY][100] = (datetime.now(UTC) - timedelta(minutes=1), entry[1])
    purge_expired_ephemeral_states(bot_data)
    assert 100 not in bot_data[CUSTOM_PERSONA_STATES_KEY]


@pytest.mark.asyncio
async def test_profile_and_llm_callbacks_clear_conflicting_text_states(tmp_path: Path) -> None:
    """Profile and LLM callbacks clear conflicting text states while preserving their own."""
    from app.telegram.features.llm_setup import handle_llm_callback
    from app.telegram.state import (
        ADMIN_ANNOUNCE_STATES_KEY,
        LLM_SETUP_STATES_KEY,
        WEEKLY_TIME_STATES_KEY,
        set_ephemeral_state,
    )

    settings = make_test_settings(tmp_path)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(100)
    await db.save_user_llm_config(100, TEST_LLM_CONFIG)
    await db.update_user_locale(
        100, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    i18n = I18nService(settings.i18n_locales_dir)
    all_keys = (
        CUSTOM_PERSONA_STATES_KEY,
        WEEKLY_TIME_STATES_KEY,
        ADMIN_ANNOUNCE_STATES_KEY,
        LLM_SETUP_STATES_KEY,
    )

    def seed_all(bot_data: dict[str, object]) -> None:
        for key in all_keys:
            state_map = bot_data.setdefault(key, {})
            assert isinstance(state_map, dict)
            set_ephemeral_state(state_map, 100, "stale")

    for callback_data, keep_key, is_llm in (
        ("prof:persona_custom", CUSTOM_PERSONA_STATES_KEY, False),
        ("prof:wday:1", WEEKLY_TIME_STATES_KEY, False),
        ("llm:pick:google", LLM_SETUP_STATES_KEY, True),
        ("llm:tier:default", LLM_SETUP_STATES_KEY, True),
    ):
        bot_data: dict[str, object] = {"settings": settings, "db": db, "i18n": i18n}
        seed_all(bot_data)
        ctx = SimpleNamespace(bot=SimpleNamespace(), bot_data=bot_data)
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=100),
            callback_query=SimpleNamespace(
                data=callback_data,
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            ),
        )
        if is_llm:
            await handle_llm_callback(update, ctx)
        else:
            await handle_callback_query(update, ctx)

        for key in all_keys:
            state_map = bot_data.get(key, {})
            assert isinstance(state_map, dict)
            if key == keep_key:
                assert 100 in state_map, f"{callback_data} must keep {key}"
            else:
                assert 100 not in state_map, f"{callback_data} must clear {key}"
