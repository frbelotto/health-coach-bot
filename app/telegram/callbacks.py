from __future__ import annotations

import html
import logging
from datetime import datetime
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from app.ai.models import MealAnalysisResult
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthAPIError, GoogleHealthAuthError, GoogleHealthClient
from app.google_health.models import (
    build_hydration_log_payload,
    build_nutrition_log_payload,
)
from app.telegram.formatters import format_meal_preview

logger = logging.getLogger(__name__)


def build_draft_keyboard(draft_id: int, granularity_mode: str, has_multiple_items: bool) -> InlineKeyboardMarkup:
    """Build the inline keyboard for confirming, toggling granularity, or cancelling a meal draft."""
    buttons: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("✅ Save to Google Health", callback_data=f"save:{draft_id}")]
    ]
    second_row: list[InlineKeyboardButton] = []
    if has_multiple_items:
        toggle_label = (
            "📦 Group into 1 entry"
            if granularity_mode == "separated"
            else "🧩 Split items"
        )
        second_row.append(InlineKeyboardButton(toggle_label, callback_data=f"toggle:{draft_id}"))
    second_row.append(InlineKeyboardButton("❌ Cancel", callback_data=f"cancel:{draft_id}"))
    buttons.append(second_row)
    return InlineKeyboardMarkup(buttons)


def build_undo_keyboard(entry_ids: list[int]) -> InlineKeyboardMarkup:
    """Build the inline Undo keyboard for recently logged entries."""
    joined = ",".join(str(eid) for eid in entry_ids)
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("↩️ Undo", callback_data=f"undo:{joined}")]]
    )


def _cleanup_media_files(paths: list[str], media_cache_dir: Path) -> None:
    """Delete temporary media files only if they resolve inside media_cache_dir."""
    resolved_cache_dir = media_cache_dir.resolve()
    for raw in paths:
        try:
            candidate = Path(raw).resolve()
            if not candidate.is_relative_to(resolved_cache_dir):
                logger.warning("Skipping media cleanup outside media_cache_dir: %s", raw)
                continue
            candidate.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to remove temporary media %s: %s", raw, exc)


async def _rollback_created_entries(
    gh_client: GoogleHealthClient,
    nutrition_names: list[str],
    hydration_names: list[str],
) -> bool:
    """Best-effort rollback of already-created Google Health entries after a partial save failure."""
    rollback_ok = True
    if nutrition_names:
        try:
            await gh_client.batch_delete("nutrition-log", nutrition_names)
        except Exception:
            logger.exception("Failed to roll back nutrition-log entries during partial save failure")
            rollback_ok = False
    if hydration_names:
        try:
            await gh_client.batch_delete("hydration-log", hydration_names)
        except Exception:
            logger.exception("Failed to roll back hydration-log entries during partial save failure")
            rollback_ok = False
    return rollback_ok


async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline button callbacks for meal drafts (toggle, cancel, save) and undo."""
    query = update.callback_query
    if not query or not query.data:
        return

    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    gh_client: GoogleHealthClient = context.bot_data["gh_client"]

    user = update.effective_user
    if not user or settings.allowed_telegram_user_id <= 0 or user.id != settings.allowed_telegram_user_id:
        await query.answer("Unauthorized access.", show_alert=True)
        return

    await query.answer()
    action, _, target = query.data.partition(":")

    if action == "toggle":
        try:
            draft_id = int(target)
        except ValueError:
            await query.edit_message_text("⚠️ Invalid draft identifier.")
            return
        draft = await db.get_meal_draft(draft_id)
        if not draft or draft.telegram_user_id != user.id or draft.status != "active":
            await query.edit_message_text("⏳ This draft has already been finalized or expired.")
            return

        new_mode = "grouped" if draft.granularity_mode == "separated" else "separated"
        await db.update_meal_draft(draft_id, granularity_mode=new_mode)
        analysis = MealAnalysisResult.model_validate_json(draft.draft_json)
        text = format_meal_preview(analysis, granularity_mode=new_mode, tz=settings.tz)
        keyboard = build_draft_keyboard(draft_id, new_mode, len(analysis.items) > 1)
        await query.edit_message_text(text=text, parse_mode="HTML", reply_markup=keyboard)
        return

    if action == "cancel":
        try:
            draft_id = int(target)
        except ValueError:
            await query.edit_message_text("⚠️ Invalid draft identifier.")
            return
        draft = await db.get_meal_draft(draft_id)
        if not draft or draft.telegram_user_id != user.id or draft.status != "active":
            await query.edit_message_text("⏳ This draft has already been finalized or expired.")
            return
        _cleanup_media_files(draft.media_paths, settings.media_cache_dir)
        await db.update_meal_draft(
            draft_id,
            status="cancelled",
            message_history_json="",
            media_paths=[],
        )
        await query.edit_message_text("❌ Entry cancelled and temporary media removed.")
        return

    if action == "save":
        try:
            draft_id = int(target)
        except ValueError:
            await query.edit_message_text("⚠️ Invalid draft identifier.")
            return
        draft = await db.get_meal_draft(draft_id)
        if not draft or draft.telegram_user_id != user.id or draft.status != "active":
            await query.edit_message_text("⏳ This draft has already been finalized or expired.")
            return

        analysis = MealAnalysisResult.model_validate_json(draft.draft_json)
        consumed_at = analysis.parsed_consumed_at(datetime.now(settings.tz))
        nutrition_names: list[str] = []
        hydration_names: list[str] = []

        try:
            if analysis.items:
                if draft.granularity_mode == "grouped" or len(analysis.items) == 1:
                    payload = build_nutrition_log_payload(
                        food_display_name=analysis.summary_title,
                        meal_type=analysis.meal_type,
                        consumed_at=consumed_at,
                        tz=settings.tz,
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
                            tz=settings.tz,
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
                    tz=settings.tz,
                )
                hydration_names.append(await gh_client.create_hydration_log(h_payload))

        except (GoogleHealthAuthError, GoogleHealthAPIError) as exc:
            logger.exception("Failed to save meal draft %s to Google Health", draft_id)
            rollback_msg = ""
            if nutrition_names or hydration_names:
                rollback_ok = await _rollback_created_entries(gh_client, nutrition_names, hydration_names)
                if rollback_ok:
                    rollback_msg = " Any partially saved items were automatically rolled back."
                else:
                    rollback_msg = " Automatic rollback of partially saved items could not be completed."

            if isinstance(exc, GoogleHealthAuthError):
                await query.message.reply_text(
                    f"🔐 {exc}\nUse /auth to connect your account.{rollback_msg}"
                )
            else:
                await query.message.reply_text(
                    f"⚠️ Failed to save to Google Health. Please try again later.{rollback_msg}"
                )
            return

        entry_ids: list[int] = []
        if nutrition_names:
            rec = await db.create_logged_entry(
                draft_id=draft.id,
                telegram_user_id=user.id,
                data_type="nutrition-log",
                resource_names=nutrition_names,
                summary_text=analysis.summary_title,
            )
            entry_ids.append(rec.id)
        if hydration_names:
            rec = await db.create_logged_entry(
                draft_id=draft.id,
                telegram_user_id=user.id,
                data_type="hydration-log",
                resource_names=hydration_names,
                summary_text=f"Hydration ({analysis.total_hydration_ml:.0f} ml)",
            )
            entry_ids.append(rec.id)

        _cleanup_media_files(draft.media_paths, settings.media_cache_dir)
        await db.update_meal_draft(
            draft.id,
            status="saved",
            message_history_json="",
            media_paths=[],
        )

        msg = (
            f"✅ <b>Saved to Google Health!</b>\n"
            f"🍽️ {html.escape(analysis.summary_title)}"
        )
        if analysis.items:
            msg += f" — {analysis.total_calories_kcal:.0f} kcal ({len(nutrition_names)} entry/entries)"
        if hydration_names:
            msg += f"\n💧 Hydration: {analysis.total_hydration_ml:.0f} ml"

        reply_markup = build_undo_keyboard(entry_ids) if entry_ids else None
        await query.edit_message_text(text=msg, parse_mode="HTML", reply_markup=reply_markup)
        return

    if action == "undo":
        entry_ids = [int(x) for x in target.split(",") if x.isdigit()]
        if not entry_ids:
            await query.edit_message_text("⚠️ No entries found to undo.")
            return

        try:
            for eid in entry_ids:
                entry = await db.get_logged_entry(eid)
                if not entry or entry.telegram_user_id != user.id or entry.undone:
                    continue
                await gh_client.batch_delete(entry.data_type, entry.resource_names)
                await db.mark_logged_entry_undone(eid)
        except GoogleHealthAuthError as exc:
            await query.message.reply_text(f"🔐 {exc}")
            return
        except GoogleHealthAPIError:
            logger.exception("Failed to undo entries %s in Google Health", entry_ids)
            await query.message.reply_text("⚠️ Failed to undo entry in Google Health. Please try again later.")
            return

        await query.edit_message_text("↩️ Entry successfully removed from Google Health.")
