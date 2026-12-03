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
    buttons: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("✅ Salvar no Google Health", callback_data=f"save:{draft_id}")]
    ]
    second_row: list[InlineKeyboardButton] = []
    if has_multiple_items:
        toggle_label = (
            "📦 Agrupar em 1 registro"
            if granularity_mode == "separated"
            else "🧩 Separar itens"
        )
        second_row.append(InlineKeyboardButton(toggle_label, callback_data=f"toggle:{draft_id}"))
    second_row.append(InlineKeyboardButton("❌ Cancelar", callback_data=f"cancel:{draft_id}"))
    buttons.append(second_row)
    return InlineKeyboardMarkup(buttons)


def build_undo_keyboard(entry_ids: list[int]) -> InlineKeyboardMarkup:
    joined = ",".join(str(eid) for eid in entry_ids)
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("↩️ Desfazer envio", callback_data=f"undo:{joined}")]]
    )


def _cleanup_media_files(paths: list[str]) -> None:
    for raw in paths:
        try:
            Path(raw).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Não foi possível remover mídia temporária %s: %s", raw, exc)


async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    gh_client: GoogleHealthClient = context.bot_data["gh_client"]

    user = update.effective_user
    if not user or user.id != settings.allowed_telegram_user_id:
        await query.answer("Acesso não autorizado.", show_alert=True)
        return

    await query.answer()
    action, _, target = query.data.partition(":")

    if action == "toggle":
        draft_id = int(target)
        draft = await db.get_meal_draft(draft_id)
        if not draft or draft.status != "active":
            await query.edit_message_text("⏳ Este rascunho já foi finalizado ou expirou.")
            return

        new_mode = "grouped" if draft.granularity_mode == "separated" else "separated"
        await db.update_meal_draft(draft_id, granularity_mode=new_mode)
        analysis = MealAnalysisResult.model_validate_json(draft.draft_json)
        text = format_meal_preview(analysis, granularity_mode=new_mode, tz=settings.tz)
        keyboard = build_draft_keyboard(draft_id, new_mode, len(analysis.items) > 1)
        await query.edit_message_text(text=text, parse_mode="HTML", reply_markup=keyboard)
        return

    if action == "cancel":
        draft_id = int(target)
        draft = await db.get_meal_draft(draft_id)
        if not draft or draft.status != "active":
            await query.edit_message_text("⏳ Este rascunho já foi finalizado ou expirou.")
            return
        _cleanup_media_files(draft.media_paths)
        await db.update_meal_draft(
            draft_id,
            status="cancelled",
            message_history_json="",
            media_paths=[],
        )
        await query.edit_message_text("❌ Registro cancelado e mídia temporária removida.")
        return

    if action == "save":
        draft_id = int(target)
        draft = await db.get_meal_draft(draft_id)
        if not draft or draft.status != "active":
            await query.edit_message_text("⏳ Este rascunho já foi finalizado ou expirou.")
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

        except GoogleHealthAuthError as exc:
            await query.message.reply_text(f"🔐 {exc}\nUse /auth para conectar sua conta.")
            return
        except GoogleHealthAPIError as exc:
            logger.exception("Erro ao salvar no Google Health")
            await query.message.reply_text(f"⚠️ Erro ao enviar para o Google Health: {exc.message}")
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
                summary_text=f"Hidratação ({analysis.total_hydration_ml:.0f} ml)",
            )
            entry_ids.append(rec.id)

        _cleanup_media_files(draft.media_paths)
        await db.update_meal_draft(
            draft.id,
            status="saved",
            message_history_json="",
            media_paths=[],
        )

        msg = (
            f"✅ <b>Salvo no Google Health!</b>\n"
            f"🍽️ {html.escape(analysis.summary_title)}"
        )
        if analysis.items:
            msg += f" — {analysis.total_calories_kcal:.0f} kcal ({len(nutrition_names)} registro(s))"
        if hydration_names:
            msg += f"\n💧 Hidratação: {analysis.total_hydration_ml:.0f} ml"

        reply_markup = build_undo_keyboard(entry_ids) if entry_ids else None
        await query.edit_message_text(text=msg, parse_mode="HTML", reply_markup=reply_markup)
        return

    if action == "undo":
        entry_ids = [int(x) for x in target.split(",") if x.isdigit()]
        if not entry_ids:
            await query.edit_message_text("⚠️ Nenhum registro encontrado para desfazer.")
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
        except GoogleHealthAPIError as exc:
            await query.message.reply_text(f"⚠️ Erro ao desfazer no Google Health: {exc.message}")
            return

        await query.edit_message_text("↩️ Registro removido do Google Health com sucesso.")
