from __future__ import annotations

import html
from datetime import datetime
from zoneinfo import ZoneInfo

from app.ai.models import MealAnalysisResult
from app.db import UserProfileRecord
from app.google_health.models import DailyHealthSummary, MealType

MEAL_TYPE_LABELS = {
    MealType.BREAKFAST: "Breakfast",
    MealType.LUNCH: "Lunch",
    MealType.DINNER: "Dinner",
    MealType.SNACK: "Snack",
    MealType.MEAL_TYPE_UNSPECIFIED: "Meal",
}


def format_meal_preview(
    result: MealAnalysisResult,
    *,
    granularity_mode: str,
    tz: ZoneInfo,
) -> str:
    """Format the detailed meal/hydration preview in Telegram-safe HTML."""
    consumed_dt = result.parsed_consumed_at(datetime.now(tz))
    if consumed_dt.tzinfo is None:
        consumed_dt = consumed_dt.replace(tzinfo=tz)
    else:
        consumed_dt = consumed_dt.astimezone(tz)

    meal_label = MEAL_TYPE_LABELS.get(result.meal_type, "Meal")
    granularity_label = (
        "Separated items" if granularity_mode == "separated" else "Single entry (grouped)"
    )

    lines: list[str] = [
        f"🍽️ <b>{html.escape(result.summary_title)}</b>",
        f"🕒 {consumed_dt.strftime('%Y-%m-%d %H:%M')} • <b>{meal_label}</b>",
    ]

    if result.items:
        lines.append(f"📦 Mode: <i>{granularity_label}</i>\n")
        for idx, item in enumerate(result.items, start=1):
            lines.append(
                f"{idx}. <b>{html.escape(item.name)}</b> ({html.escape(item.portion_description)})\n"
                f"   • {item.calories_kcal:.0f} kcal | "
                f"P: {item.protein_grams:.1f}g | "
                f"C: {item.carbs_grams:.1f}g | "
                f"F: {item.fat_grams:.1f}g"
            )
        lines.append(
            f"\n📊 <b>Total:</b> {result.total_calories_kcal:.0f} kcal • "
            f"Protein: {result.total_protein_grams:.1f}g • "
            f"Carbs: {result.total_carbs_grams:.1f}g • "
            f"Fat: {result.total_fat_grams:.1f}g"
        )

    if result.hydration:
        lines.append("\n💧 <b>Hydration:</b>")
        for h in result.hydration:
            lines.append(f"   • {html.escape(h.beverage_name)}: {h.milliliters:.0f} ml")

    if result.confidence_note:
        lines.append(f"\n💡 <i>{html.escape(result.confidence_note)}</i>")

    lines.append(
        "\n✏️ <i>Send text or voice to adjust (e.g., 'only ate half', 'lunch at 12:30') or confirm below:</i>"
    )
    return "\n".join(lines)


def format_daily_summary(summary: DailyHealthSummary) -> str:
    """Format the deterministic /today summary without consuming AI quota."""
    lines = [
        f"📅 <b>Summary for {summary.day.strftime('%Y-%m-%d')}</b>\n",
        f"🍽️ <b>Nutrition:</b> {summary.calories_consumed_kcal:.0f} kcal",
        f"   • Protein: {summary.protein_grams:.1f}g | Carbs: {summary.carbs_grams:.1f}g | Fat: {summary.fat_grams:.1f}g | Fiber: {summary.fiber_grams:.1f}g",
        f"💧 <b>Hydration:</b> {summary.hydration_ml:.0f} ml",
        f"👟 <b>Steps:</b> {summary.steps:,}",
        f"🔥 <b>Active calories:</b> {summary.active_calories_kcal:.0f} kcal",
    ]

    if summary.sleep_sessions:
        total_sleep = sum(s.total_minutes_asleep for s in summary.sleep_sessions)
        hours, mins = divmod(total_sleep, 60)
        lines.append(f"😴 <b>Sleep:</b> {hours}h {mins:02d}m")
    else:
        lines.append("😴 <b>Sleep:</b> no records today")

    if summary.exercises:
        lines.append("🏃 <b>Exercises:</b>")
        for ex in summary.exercises:
            cal_str = f" ({ex.calories_kcal:.0f} kcal)" if ex.calories_kcal else ""
            lines.append(f"   • {html.escape(ex.exercise_type)}: {ex.duration_minutes} min{cal_str}")
    else:
        lines.append("🏃 <b>Exercises:</b> none logged today")

    return "\n".join(lines)


def format_profile(
    profile: UserProfileRecord | None,
    *,
    active_language: str | None = None,
) -> str:
    """Format the user's optional Coach profile in Telegram-safe HTML."""
    if not profile:
        return (
            "👤 <b>Coach Profile</b>\n\n"
            "No personal data configured yet.\n"
            "You can tell me naturally in chat (e.g., <i>'my goal is body recomposition, I don't eat red meat'</i>) "
            "or use <code>/profile clear</code> to reset."
        )

    display_lang = (profile.preferred_language or active_language or "").strip()
    lang_line = (
        f"🌐 <b>AI Language:</b> {html.escape(display_lang)}\n"
        if display_lang
        else ""
    )
    return (
        "👤 <b>Coach Profile</b>\n\n"
        f"🎯 <b>Goal:</b> {html.escape(profile.goal or 'not set')}\n"
        f"🥗 <b>Preferences:</b> {html.escape(profile.dietary_preferences or 'not set')}\n"
        f"⚠️ <b>Restrictions:</b> {html.escape(profile.restrictions or 'none')}\n"
        f"📝 <b>Notes:</b> {html.escape(profile.notes or '-')}\n"
        f"{lang_line}\n"
        "<i>To update, just tell me in chat or use /profile clear.</i>"
    )
