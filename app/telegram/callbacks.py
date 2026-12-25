"""Thin inline callback dispatcher routing authorized updates to domain feature handlers."""

import contextlib
import logging
from typing import TYPE_CHECKING

from telegram import Update
from telegram.ext import ContextTypes

from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.i18n.service import I18nService, i18n_for_user
from app.observability import bind_user_context
from app.telegram.auth import get_authorized_user
from app.telegram.concurrency import get_user_locks
from app.telegram.deps import get_observability_hub, scope_gh_client
from app.telegram.features.account import handle_deldata_callback, handle_privacy_callback
from app.telegram.features.admin_announce import handle_announce_callback
from app.telegram.features.admin_stats import handle_stats_callback
from app.telegram.features.feedback import handle_feedback_callback
from app.telegram.features.meal_callbacks import handle_meal_callback
from app.telegram.features.profile import handle_profile_callback
from app.telegram.messaging import answer_callback_safe, edit_query_message_safe

if TYPE_CHECKING:
    from app.telegram.retry import RetryQueueService

logger = logging.getLogger(__name__)


def _needs_user_lock(action: str, target: str) -> bool:
    """Return True when a callback action mutates per-user state and requires serialization."""
    if action in ("save", "cancel", "toggle", "undo", "ann", "fb"):
        return True
    if action == "deldata" and target == "confirm":
        return True
    return action == "prof"


async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Authorize, optionally lock per-user, and dispatch inline button callbacks by prefix."""
    query = update.callback_query
    if not query or not query.data:
        return

    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    raw_gh: GoogleHealthClient | None = context.bot_data.get("gh_client")
    i18n_service: I18nService = context.bot_data["i18n"]

    user = update.effective_user
    active_user = await get_authorized_user(update, db)
    if not user or active_user is None:
        await answer_callback_safe(
            query, i18n_service.msg("callbacks.unauthorized"), show_alert=True
        )
        return

    await answer_callback_safe(query)
    action, _, target = query.data.partition(":")
    hub = get_observability_hub(getattr(context, "bot_data", None))
    with bind_user_context(user.id, hub=hub):
        logger.info("Callback action=%s target=%s (user=%s)", action, target, user.id)

        async with contextlib.AsyncExitStack() as stack:
            if _needs_user_lock(action, target):
                await stack.enter_async_context(get_user_locks(context.bot_data).acquire(user.id))
                refreshed = await db.get_user(user.id)
                if refreshed is None:
                    return
                active_user = refreshed

            i18n = i18n_for_user(i18n_service, active_user)
            gh_client = (
                scope_gh_client(raw_gh, user.id, i18n.language_code) if raw_gh is not None else None
            )

            if action == "privacy":
                await handle_privacy_callback(
                    query=query,
                    target=target,
                    user_id=user.id,
                    settings=settings,
                    db=db,
                    i18n=i18n,
                )
                return

            if action == "deldata":
                await handle_deldata_callback(
                    context=context,
                    query=query,
                    target=target,
                    active_user=active_user,
                    settings=settings,
                    db=db,
                    i18n=i18n,
                )
                return

            if action == "ann":
                await handle_announce_callback(
                    context=context,
                    query=query,
                    target=target,
                    active_user=active_user,
                    settings=settings,
                    db=db,
                    i18n=i18n,
                )
                return

            if action == "stats":
                await handle_stats_callback(
                    context=context,
                    query=query,
                    target=target,
                    active_user=active_user,
                    settings=settings,
                    db=db,
                    i18n=i18n,
                )
                return

            if action == "fb":
                await handle_feedback_callback(
                    context=context,
                    query=query,
                    target=target,
                    active_user=active_user,
                    settings=settings,
                    db=db,
                    i18n=i18n,
                )
                return

            if action == "prof":
                await handle_profile_callback(
                    update=update,
                    context=context,
                    query=query,
                    target=target,
                    active_user=active_user,
                    db=db,
                    i18n=i18n,
                )
                return

            if action in ("toggle", "cancel", "save", "undo"):
                if gh_client is None:
                    logger.error(
                        "GoogleHealthClient missing while handling meal callback %s", action
                    )
                    return
                await handle_meal_callback(
                    context=context,
                    query=query,
                    action=action,
                    target=target,
                    active_user=active_user,
                    db=db,
                    gh_client=gh_client,
                    i18n=i18n,
                )
                return

            if action == "cancel_retry":
                retry_queue: RetryQueueService | None = context.bot_data.get("retry_queue")
                cancelled = await retry_queue.cancel_task(target, user.id) if retry_queue else False
                msg_key = "ai_retry.cancelled" if cancelled else "ai_retry.already_finished"
                await edit_query_message_safe(query, i18n.msg(msg_key))
                return

            if action == "retry_now":
                retry_queue = context.bot_data.get("retry_queue")
                if not retry_queue:
                    await edit_query_message_safe(query, i18n.msg("ai_retry.already_finished"))
                    return
                status = await retry_queue.execute_task(
                    target,
                    bot=context.bot,
                    job_queue=context.job_queue,
                    i18n=i18n,
                    manual_trigger=True,
                    requester_user_id=user.id,
                )
                if status == "forbidden":
                    logger.warning(
                        "Blocked unauthorized retry_now attempt (user=%s, task=%s)", user.id, target
                    )
                    return
                if status == "in_progress":
                    return
                if status == "unavailable":
                    await edit_query_message_safe(query, i18n.msg("ai_retry.already_finished"))
