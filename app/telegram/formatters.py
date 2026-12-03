from __future__ import annotations

import html
from datetime import datetime
from zoneinfo import ZoneInfo

from app.ai.models import MealAnalysisResult
from app.db import UserProfileRecord
from app.google_health.models import DailyHealthSummary, MealType

MEAL_TYPE_LABELS = {
    MealType.BREAKFAST: "Café da manhã",
    MealType.LUNCH: "Almoço",
    MealType.DINNER: "Jantar",
    MealType.SNACK: "Lanche",
    MealType.MEAL_TYPE_UNSPECIFIED: "Refeição",
}


def format_meal_preview(
    result: MealAnalysisResult,
    *,
    granularity_mode: str,
    tz: ZoneInfo,
) -> str:
    """Formata a prévia detalhada da refeição/hidratação em HTML seguro para Telegram."""
    consumed_dt = result.parsed_consumed_at(datetime.now(tz))
    if consumed_dt.tzinfo is None:
        consumed_dt = consumed_dt.replace(tzinfo=tz)
    else:
        consumed_dt = consumed_dt.astimezone(tz)

    meal_label = MEAL_TYPE_LABELS.get(result.meal_type, "Refeição")
    granularity_label = (
        "Itens separados" if granularity_mode == "separated" else "Registro único (agrupado)"
    )

    lines: list[str] = [
        f"🍽️ <b>{html.escape(result.summary_title)}</b>",
        f"🕒 {consumed_dt.strftime('%d/%m/%Y %H:%M')} • <b>{meal_label}</b>",
    ]

    if result.items:
        lines.append(f"📦 Modo: <i>{granularity_label}</i>\n")
        for idx, item in enumerate(result.items, start=1):
            lines.append(
                f"{idx}. <b>{html.escape(item.name)}</b> ({html.escape(item.portion_description)})\n"
                f"   • {item.calories_kcal:.0f} kcal | "
                f"P: {item.protein_grams:.1f}g | "
                f"C: {item.carbs_grams:.1f}g | "
                f"G: {item.fat_grams:.1f}g"
            )
        lines.append(
            f"\n📊 <b>Total:</b> {result.total_calories_kcal:.0f} kcal • "
            f"Prot: {result.total_protein_grams:.1f}g • "
            f"Carb: {result.total_carbs_grams:.1f}g • "
            f"Gord: {result.total_fat_grams:.1f}g"
        )

    if result.hydration:
        lines.append("\n💧 <b>Hidratação:</b>")
        for h in result.hydration:
            lines.append(f"   • {html.escape(h.beverage_name)}: {h.milliliters:.0f} ml")

    if result.confidence_note:
        lines.append(f"\n💡 <i>{html.escape(result.confidence_note)}</i>")

    lines.append(
        "\n✏️ <i>Envie texto ou áudio para ajustar (ex.: 'comi só metade', 'almoço às 12h30') ou confirme abaixo:</i>"
    )
    return "\n".join(lines)


def format_daily_summary(summary: DailyHealthSummary) -> str:
    """Formata o resumo determinístico do comando /hoje sem gastar cota de IA."""
    lines = [
        f"📅 <b>Resumo de {summary.day.strftime('%d/%m/%Y')}</b>\n",
        f"🍽️ <b>Alimentação:</b> {summary.calories_consumed_kcal:.0f} kcal",
        f"   • Proteína: {summary.protein_grams:.1f}g | Carb: {summary.carbs_grams:.1f}g | Gord: {summary.fat_grams:.1f}g | Fibras: {summary.fiber_grams:.1f}g",
        f"💧 <b>Hidratação:</b> {summary.hydration_ml:.0f} ml",
        f"👟 <b>Passos:</b> {summary.steps:,}".replace(",", "."),
        f"🔥 <b>Calorias ativas:</b> {summary.active_calories_kcal:.0f} kcal",
    ]

    if summary.sleep_sessions:
        total_sleep = sum(s.total_minutes_asleep for s in summary.sleep_sessions)
        hours, mins = divmod(total_sleep, 60)
        lines.append(f"😴 <b>Sono:</b> {hours}h{mins:02d}min")
    else:
        lines.append("😴 <b>Sono:</b> sem registros hoje")

    if summary.exercises:
        lines.append("🏃 <b>Exercícios:</b>")
        for ex in summary.exercises:
            cal_str = f" ({ex.calories_kcal:.0f} kcal)" if ex.calories_kcal else ""
            lines.append(f"   • {html.escape(ex.exercise_type)}: {ex.duration_minutes} min{cal_str}")
    else:
        lines.append("🏃 <b>Exercícios:</b> nenhum registrado hoje")

    return "\n".join(lines)


def format_profile(profile: UserProfileRecord | None) -> str:
    if not profile:
        return (
            "👤 <b>Perfil do Coach</b>\n\n"
            "Nenhum dado configurado ainda.\n"
            "Você pode me dizer naturalmente no chat (ex.: <i>'meu objetivo é recomposição corporal, não como carne vermelha'</i>) "
            "ou usar <code>/perfil limpar</code> para resetar."
        )
    return (
        "👤 <b>Perfil do Coach</b>\n\n"
        f"🎯 <b>Objetivo:</b> {html.escape(profile.goal or 'não informado')}\n"
        f"🥗 <b>Preferências:</b> {html.escape(profile.dietary_preferences or 'não informadas')}\n"
        f"⚠️ <b>Restrições:</b> {html.escape(profile.restrictions or 'nenhuma')}\n"
        f"📝 <b>Notas:</b> {html.escape(profile.notes or '-')}\n\n"
        "<i>Para alterar, basta me falar no chat ou usar /perfil limpar.</i>"
    )
