"""Meal draft inline callbacks: granularity toggle, cancel, save/rollback, and undo."""

from __future__ import annotations

import html
import logging
from datetime import datetime
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.ai.models import MealAnalysisResult
from app.db import Database, MealDraftRecord, UserRecord
from app.google_health.client import GoogleHealthClient
from app.google_health.models import build_hydration_log_payload, build_nutrition_log_payload
from app.google_health.queries import get_today_meal_context
from app.google_health.scoped import (
    GoogleHealthAPIError,
    GoogleHealthAuthError,
    ScopedGoogleHealthClient,
)
from app.i18n.service import I18nLike
from app.telegram.features.meals import build_draft_keyboard, build_undo_keyboard
from app.telegram.formatters import format_meal_preview, format_post_save_daily_totals
from app.telegram.messaging import (
    edit_query_message_safe,
    reply_callback_error_safe,
    send_message_safe,
)
from app.telegram.state import (
    finalized_key,
    get_in_flight_drafts,
    is_already_finalized,
    mark_finalized,
)

logger = logging.getLogger(__name__)


async def _load_active_owned_draft(
    db: Database,
    query: Any,
    target: str,
    user_id: int,
    i18n: I18nLike,
) -> MealDraftRecord | None:
    """Parse draft ID, verify ownership and active status, or edit query with error notice."""
    try:
        draft_id = int(target)
    except ValueError:
        await edit_query_message_safe(query, i18n.msg("callbacks.invalid_draft"))
        return None
    draft = await db.get_meal_draft(draft_id)
    if not draft or draft.telegram_user_id != user_id or draft.status != "active":
        await edit_query_message_safe(query, i18n.msg("callbacks.draft_expired"))
        return None
    return draft


async def _rollback_created_entries(
    gh_client: GoogleHealthClient | ScopedGoogleHealthClient,
    nutrition_names: list[str],
    hydration_names: list[str],
) -> bool:
    """Best-effort rollback of already-created Google Health entries after a partial save failure."""
    rollback_ok = True
    for data_type, names in (
        ("nutrition-log", nutrition_names),
        ("hydration-log", hydration_names),
    ):
        if not names:
            continue
        try:
            await gh_client.batch_delete(data_type, names)
        except Exception:
            logger.exception(
                "Failed to roll back %s entries during partial save failure", data_type
            )
            rollback_ok = False
    return rollback_ok


async def _handle_toggle(
    *,
    query: Any,
    target: str,
    active_user: UserRecord,
    db: Database,
    i18n: I18nLike,
) -> None:
    """Toggle a meal draft between grouped and separated logging granularity."""
    draft = await _load_active_owned_draft(db, query, target, active_user.telegram_user_id, i18n)
    if draft is None:
        return
    new_mode = "grouped" if draft.granularity_mode == "separated" else "separated"
    await db.update_meal_draft(draft.id, granularity_mode=new_mode)
    analysis = MealAnalysisResult.model_validate_json(draft.draft_json)
    text = format_meal_preview(
        analysis,
        granularity_mode=new_mode,
        tz=i18n.tz,
        i18n=i18n,
        show_life_impact=active_user.coach_life_impact_enabled,
    )
    keyboard = build_draft_keyboard(draft.id, new_mode, len(analysis.items) > 1, i18n)
    await edit_query_message_safe(query, text=text, parse_mode="HTML", reply_markup=keyboard)


async def _handle_cancel(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    action: str,
    target: str,
    user_id: int,
    db: Database,
    i18n: I18nLike,
) -> None:
    """Delete an active meal draft idempotently."""
    fkey = finalized_key(user_id, action, target, query)
    if is_already_finalized(context.bot_data, fkey):
        return
    draft = await _load_active_owned_draft(db, query, target, user_id, i18n)
    if draft is None:
        return
    await db.delete_meal_draft(draft.id)
    mark_finalized(context.bot_data, fkey)
    await edit_query_message_safe(query, i18n.msg("callbacks.cancelled"))


async def _handle_save(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    action: str,
    target: str,
    active_user: UserRecord,
    db: Database,
    gh_client: GoogleHealthClient | ScopedGoogleHealthClient,
    i18n: I18nLike,
) -> None:
    """Persist an active meal draft to Google Health with rollback on partial failure."""
    user_id = active_user.telegram_user_id
    fkey = finalized_key(user_id, action, target, query)
    if is_already_finalized(context.bot_data, fkey):
        return
    try:
        draft_id = int(target)
    except ValueError:
        await edit_query_message_safe(query, i18n.msg("callbacks.invalid_draft"))
        return

    in_flight = get_in_flight_drafts(context.bot_data)
    in_flight.add(draft_id)
    try:
        draft = await _load_active_owned_draft(db, query, target, user_id, i18n)
        if draft is None:
            return
        analysis = MealAnalysisResult.model_validate_json(draft.draft_json)
        if analysis.is_empty:
            cancel_kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton(i18n.button("cancel"), callback_data=f"cancel:{draft.id}")]]
            )
            await edit_query_message_safe(
                query, i18n.msg("callbacks.empty_draft"), reply_markup=cancel_kb
            )
            return

        consumed_at = analysis.parsed_consumed_at(datetime.now(i18n.tz))
        nutrition_names: list[str] = []
        hydration_names: list[str] = []

        try:
            if analysis.items:
                if draft.granularity_mode == "grouped" or len(analysis.items) == 1:
                    payload = build_nutrition_log_payload(
                        food_display_name=analysis.summary_title,
                        meal_type=analysis.meal_type,
                        consumed_at=consumed_at,
                        tz=i18n.tz,
                        calories_kcal=analysis.total_calories_kcal,
                        carbs_grams=analysis.total_carbs_grams,
                        fat_grams=analysis.total_fat_grams,
                        protein_grams=analysis.total_protein_grams,
                        fiber_grams=analysis.total_fiber_grams,
                        sugar_grams=sum(i.sugar_grams for i in analysis.items),
                        sodium_mg=sum(i.sodium_mg for i in analysis.items),
                        saturated_fat_grams=sum(i.saturated_fat_grams for i in analysis.items),
                    )
                    nutrition_names.append(await gh_client.create_nutrition_log(payload))
                else:
                    for item in analysis.items:
                        payload = build_nutrition_log_payload(
                            food_display_name=item.name,
                            meal_type=analysis.meal_type,
                            consumed_at=consumed_at,
                            tz=i18n.tz,
                            calories_kcal=item.calories_kcal,
                            carbs_grams=item.carbs_grams,
                            fat_grams=item.fat_grams,
                            protein_grams=item.protein_grams,
                            fiber_grams=item.fiber_grams,
                            sugar_grams=item.sugar_grams,
                            sodium_mg=item.sodium_mg,
                            saturated_fat_grams=item.saturated_fat_grams,
                        )
                        nutrition_names.append(await gh_client.create_nutrition_log(payload))

            for h in analysis.hydration:
                h_payload = build_hydration_log_payload(
                    milliliters=h.milliliters,
                    consumed_at=consumed_at,
                    tz=i18n.tz,
                )
                hydration_names.append(await gh_client.create_hydration_log(h_payload))
        except (GoogleHealthAuthError, GoogleHealthAPIError) as exc:
            logger.exception("Failed to save meal draft %s to Google Health", draft_id)
            rollback_note = ""
            if nutrition_names or hydration_names:
                rollback_ok = await _rollback_created_entries(
                    gh_client, nutrition_names, hydration_names
                )
                rollback_note = (
                    i18n.msg("callbacks.rollback_success")
                    if rollback_ok
                    else i18n.msg("callbacks.rollback_failed")
                )
            if isinstance(exc, GoogleHealthAuthError):
                await reply_callback_error_safe(
                    context,
                    query,
                    user_id,
                    i18n.msg(
                        "callbacks.save_auth_failed",
                        auth_error=i18n.msg(f"auth_errors.{exc.error_key}"),
                        rollback_note=rollback_note,
                    ),
                )
            elif isinstance(exc, GoogleHealthAPIError) and exc.status_code == 403:
                await reply_callback_error_safe(
                    context,
                    query,
                    user_id,
                    i18n.msg("callbacks.save_missing_scope", rollback_note=rollback_note),
                    parse_mode="HTML",
                )
            else:
                await reply_callback_error_safe(
                    context,
                    query,
                    user_id,
                    i18n.msg("callbacks.save_failed", rollback_note=rollback_note),
                )
            return

        entry_ids: list[int] = []
        if nutrition_names:
            saved_tip = (
                analysis.coach_tip.strip() if active_user.coach_history_feedback_enabled else ""
            )
            rec = await db.create_logged_entry(
                draft_id=draft.id,
                telegram_user_id=user_id,
                data_type="nutrition-log",
                resource_names=nutrition_names,
                summary_text=analysis.summary_title,
                coach_tip=saved_tip,
                meal_type=analysis.meal_type.value,
            )
            entry_ids.append(rec.id)
        if hydration_names:
            rec = await db.create_logged_entry(
                draft_id=draft.id,
                telegram_user_id=user_id,
                data_type="hydration-log",
                resource_names=hydration_names,
                summary_text=f"Hydration ({analysis.total_hydration_ml:.0f} ml)",
            )
            entry_ids.append(rec.id)

        await db.delete_meal_draft(draft.id)
        mark_finalized(context.bot_data, fkey)
    finally:
        in_flight.discard(draft_id)

    msg = i18n.msg("meal.saved_header", title=html.escape(analysis.summary_title))
    if analysis.items:
        count = len(nutrition_names)
        key = "meal.saved_nutrition_one" if count == 1 else "meal.saved_nutrition_many"
        msg += i18n.msg(key, calories=f"{analysis.total_calories_kcal:.0f}", count=count)
    if hydration_names:
        msg += "\n" + i18n.msg("meal.saved_hydration", ml=f"{analysis.total_hydration_ml:.0f}")

    try:
        today_totals = await get_today_meal_context(
            gh_client, target_date=datetime.now(i18n.tz).date(), tz=i18n.tz
        )
        if today_totals is not None:
            msg += "\n\n" + format_post_save_daily_totals(today_totals, i18n=i18n)
    except Exception as exc:
        logger.debug("Skipping deterministic post-save daily totals: %s", exc)

    reply_markup = build_undo_keyboard(entry_ids, i18n) if entry_ids else None
    edited = await edit_query_message_safe(
        query, text=msg, parse_mode="HTML", reply_markup=reply_markup
    )
    if not edited and getattr(context, "bot", None) is not None:
        try:
            await send_message_safe(
                context.bot,
                chat_id=user_id,
                text=msg,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
        except TelegramError as exc:
            logger.warning("Failed to send fallback save confirmation: %s", exc)


async def _handle_undo(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    action: str,
    target: str,
    user_id: int,
    db: Database,
    gh_client: GoogleHealthClient | ScopedGoogleHealthClient,
    i18n: I18nLike,
) -> None:
    """Delete recently logged Google Health entries and their SQLite undo records."""
    fkey = finalized_key(user_id, action, target, query)
    if is_already_finalized(context.bot_data, fkey):
        return
    entry_ids = [int(x) for x in target.split(",") if x.isascii() and x.isdigit()]
    if not entry_ids:
        await edit_query_message_safe(query, i18n.msg("callbacks.undo_empty"))
        return

    deleted_count = 0
    try:
        for eid in entry_ids:
            entry = await db.get_logged_entry(eid)
            if not entry or entry.telegram_user_id != user_id:
                continue
            await gh_client.batch_delete(entry.data_type, entry.resource_names)
            await db.delete_logged_entry(eid)
            deleted_count += 1
    except GoogleHealthAuthError as exc:
        await reply_callback_error_safe(
            context, query, user_id, f"🔐 {i18n.msg(f'auth_errors.{exc.error_key}')}"
        )
        return
    except GoogleHealthAPIError:
        logger.exception("Failed to undo entries %s in Google Health", entry_ids)
        await reply_callback_error_safe(context, query, user_id, i18n.msg("callbacks.undo_failed"))
        return

    if deleted_count == 0:
        await edit_query_message_safe(query, i18n.msg("callbacks.undo_expired"))
        return

    mark_finalized(context.bot_data, fkey)
    await edit_query_message_safe(query, i18n.msg("callbacks.undo_success"))


async def handle_meal_callback(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    action: str,
    target: str,
    active_user: UserRecord,
    db: Database,
    gh_client: GoogleHealthClient | ScopedGoogleHealthClient,
    i18n: I18nLike,
) -> None:
    """Dispatch meal draft callbacks (``toggle``, ``cancel``, ``save``) and post-save ``undo``."""
    user_id = active_user.telegram_user_id
    if action == "toggle":
        await _handle_toggle(
            query=query,
            target=target,
            active_user=active_user,
            db=db,
            i18n=i18n,
        )
    elif action == "cancel":
        await _handle_cancel(
            context=context,
            query=query,
            action=action,
            target=target,
            user_id=user_id,
            db=db,
            i18n=i18n,
        )
    elif action == "save":
        await _handle_save(
            context=context,
            query=query,
            action=action,
            target=target,
            active_user=active_user,
            db=db,
            gh_client=gh_client,
            i18n=i18n,
        )
    elif action == "undo":
        await _handle_undo(
            context=context,
            query=query,
            action=action,
            target=target,
            user_id=user_id,
            db=db,
            gh_client=gh_client,
            i18n=i18n,
        )
