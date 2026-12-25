"""Health Coach views and AI workflows: /today, /summary, weekly job runner, and Strategy 30d."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from telegram import Update
from telegram.ext import ContextTypes

from app.ai.coach import generate_weekly_summary_text, run_strategy_reality_check
from app.db import Database, UserRecord
from app.google_health.client import GoogleHealthClient
from app.google_health.queries import get_daily_summary, get_health_range_summary
from app.google_health.scoped import GoogleHealthAPIError, GoogleHealthAuthError
from app.telegram.concurrency import get_user_locks
from app.telegram.deps import (
    I18nLike,
    build_coach_deps,
    effective_chat_id,
    execute_ai_flow,
    get_authorized_and_i18n,
    get_user_llm_config_or_prompt,
    refresh_user_and_i18n,
    scope_gh_client,
)
from app.telegram.formatters import format_daily_summary
from app.telegram.messaging import reply_html_safe, reply_text_for_flow
from app.telegram.progress import keep_typing

logger = logging.getLogger(__name__)


async def fetch_and_generate_weekly_summary(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    user: UserRecord,
    user_i18n: Any,
    llm_config: Any,
    gh_client: GoogleHealthClient | None = None,
) -> tuple[str | None, GoogleHealthAuthError | None]:
    """Fetch 7 days of Google Health telemetry and generate weekly summary text.

    Intent:
        Single shared weekly summary pipeline for ``/summary`` and the periodic
        weekly dispatcher job so date math, query flags, and auth errors stay aligned.
    """
    raw_gh = gh_client if gh_client is not None else context.bot_data["gh_client"]
    scoped_gh = scope_gh_client(raw_gh, user.telegram_user_id, user_i18n.language_code)
    deps = build_coach_deps(context, user, llm_config, user_i18n, gh_client=raw_gh)
    end_d = datetime.now(user_i18n.tz).date()
    start_d = end_d - timedelta(days=6)
    try:
        weekly_summary = await get_health_range_summary(
            scoped_gh,
            start_date=start_d,
            end_date=end_d,
            tz=user_i18n.tz,
            include_meal_details=False,
            include_body_lookback=True,
        )
    except GoogleHealthAuthError as exc:
        return None, exc
    text = await generate_weekly_summary_text(deps, preloaded_summary=weekly_summary)
    return text, None


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /today by fetching today's Google Health summary and formatting it deterministically."""
    auth = await get_authorized_and_i18n(update, context)
    if auth is None or not update.message:
        return
    user, i18n = auth
    gh_client = scope_gh_client(
        context.bot_data["gh_client"], user.telegram_user_id, i18n.language_code
    )
    today = datetime.now(i18n.tz).date()
    bot = getattr(context, "bot", None)
    chat_id = effective_chat_id(update)
    try:
        async with keep_typing(bot, chat_id, chat=update.message.chat):
            summary = await get_daily_summary(gh_client, target_date=today, tz=i18n.tz)
    except GoogleHealthAuthError as exc:
        await update.message.reply_text(f"🔐 {i18n.msg(f'auth_errors.{exc.error_key}')}")
        return
    except GoogleHealthAPIError:
        logger.exception("Google Health API error fetching /today data")
        await update.message.reply_text(i18n.msg("today.error"))
        return

    await reply_html_safe(update.message, format_daily_summary(summary, i18n=i18n))


async def cmd_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /summary by pre-fetching 7-day Google Health data and running a single Coach request."""
    auth = await get_authorized_and_i18n(update, context)
    if auth is None or not update.message or not update.effective_user:
        return
    user, i18n = auth
    user_id = user.telegram_user_id
    async with get_user_locks(context.bot_data).acquire(user_id):
        refreshed = await refresh_user_and_i18n(context, user_id)
        if refreshed is None:
            return
        user, i18n = refreshed
        db: Database = context.bot_data["db"]
        llm_config = await get_user_llm_config_or_prompt(update, context, user_id, i18n)
        if llm_config is None:
            return

        async def _run_summary(is_retry: bool) -> None:
            active_user, active_i18n, active_llm = user, i18n, llm_config
            if is_retry:
                ref = await refresh_user_and_i18n(context, user_id)
                if ref is None:
                    return
                active_user, active_i18n = ref
                active_llm = await db.get_user_llm_config(user_id)
                if active_llm is None:
                    await reply_text_for_flow(
                        update, context, active_i18n.msg("llm.not_configured"), is_retry=True
                    )
                    return
            text, auth_exc = await fetch_and_generate_weekly_summary(
                context=context,
                user=active_user,
                user_i18n=active_i18n,
                llm_config=active_llm,
            )
            if auth_exc is not None:
                await reply_text_for_flow(
                    update,
                    context,
                    f"🔐 {active_i18n.msg(f'auth_errors.{auth_exc.error_key}')}",
                    is_retry=is_retry,
                )
                return
            assert text is not None
            await reply_text_for_flow(update, context, text, is_retry=is_retry)

        await execute_ai_flow(
            update,
            context,
            user_i18n=i18n,
            operation=_run_summary,
            task_label="cmd_summary",
            error_msg_key="summary.error",
            log_msg="Error generating weekly summary",
            dedup_key="cmd_summary",
        )


async def handle_strategy_callback(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    active_user: UserRecord,
    db: Database,
    i18n: I18nLike,
) -> None:
    """Handle ``prof:strategy`` to run the 30-day Strategy & Reality Check flow."""
    user_id = active_user.telegram_user_id
    llm_config = await db.get_user_llm_config(user_id)
    if llm_config is None:
        if query.message:
            await query.message.reply_text(i18n.msg("llm.not_configured"))
        return

    async def _run_strategy(is_retry: bool) -> None:
        cur_user, cur_i18n, cur_llm = active_user, i18n, llm_config
        if is_retry:
            ref = await refresh_user_and_i18n(context, user_id)
            if ref is None:
                return
            cur_user, cur_i18n = ref
            cur_llm = await db.get_user_llm_config(user_id)
            if cur_llm is None:
                await reply_text_for_flow(
                    update, context, cur_i18n.msg("llm.not_configured"), is_retry=True
                )
                return
        deps = build_coach_deps(context, cur_user, cur_llm, cur_i18n)
        reply = await run_strategy_reality_check(deps)
        await reply_text_for_flow(update, context, reply, is_retry=is_retry)

    await execute_ai_flow(
        update,
        context,
        user_i18n=i18n,
        operation=_run_strategy,
        task_label="strategy_plan",
        error_msg_key="strategy.error",
        log_msg="Error running Strategy & Reality Check",
        dedup_key="strategy_plan",
        progress_text=i18n.msg("strategy.running"),
    )
