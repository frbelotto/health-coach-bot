from __future__ import annotations

import html
from datetime import datetime
from zoneinfo import ZoneInfo

from app.ai.models import MealAnalysisResult
from app.db import UserProfileRecord
from app.i18n.service import I18nService


def format_meal_preview(
    result: MealAnalysisResult,
    *,
    granularity_mode: str,
    tz: ZoneInfo,
    i18n: I18nService,
) -> str:
    """Format the detailed meal/hydration preview in localized Telegram-safe HTML."""
    consumed_dt = result.parsed_consumed_at(datetime.now(tz))
    if consumed_dt.tzinfo is None:
        consumed_dt = consumed_dt.replace(tzinfo=tz)
    else:
        consumed_dt = consumed_dt.astimezone(tz)

    meal_label = i18n.msg(f"meal.types.{result.meal_type.value}")
    granularity_label = (
        i18n.msg("meal.mode_separated")
        if granularity_mode == "separated"
        else i18n.msg("meal.mode_grouped")
    )

    lines: list[str] = [
        f"🍽️ <b>{html.escape(result.summary_title)}</b>",
        f"🕒 {consumed_dt.strftime('%Y-%m-%d %H:%M')} • <b>{html.escape(meal_label)}</b>",
    ]

    if result.items:
        lines.append(f"{i18n.msg('meal.mode_label', mode=html.escape(granularity_label))}\n")
        for idx, item in enumerate(result.items, start=1):
            macros = i18n.msg(
                "meal.item_macros",
                calories=f"{item.calories_kcal:.0f}",
                protein=f"{item.protein_grams:.1f}",
                carbs=f"{item.carbs_grams:.1f}",
                fat=f"{item.fat_grams:.1f}",
            )
            lines.append(
                f"{idx}. <b>{html.escape(item.name)}</b> ({html.escape(item.portion_description)})\n"
                f"   • {macros}"
            )
        lines.append(
            "\n"
            + i18n.msg(
                "meal.totals",
                calories=f"{result.total_calories_kcal:.0f}",
                protein=f"{result.total_protein_grams:.1f}",
                carbs=f"{result.total_carbs_grams:.1f}",
                fat=f"{result.total_fat_grams:.1f}",
            )
        )

    if result.hydration:
        lines.append(f"\n{i18n.msg('meal.hydration_header')}")
        for h in result.hydration:
            lines.append(f"   • {html.escape(h.beverage_name)}: {h.milliliters:.0f} ml")

    if result.confidence_note:
        lines.append(f"\n💡 <i>{html.escape(result.confidence_note)}</i>")

    lines.append(f"\n{i18n.msg('meal.refine_hint')}")
    return "\n".join(lines)


def format_profile(
    profile: UserProfileRecord | None,
    *,
    i18n: I18nService,
) -> str:
    """Format the user's optional Coach profile deterministically in localized Telegram HTML."""
    language_display = html.escape(f"{i18n.language_name} ({i18n.language_code})")
    timezone_display = html.escape(i18n.iana_timezone)

    if not profile:
        return i18n.msg(
            "profile.empty",
            language=language_display,
            timezone=timezone_display,
        )

    not_set = i18n.msg("profile.not_set")
    none_value = i18n.msg("profile.none_value")
    return i18n.msg(
        "profile.filled",
        goal=html.escape(profile.goal or not_set),
        preferences=html.escape(profile.dietary_preferences or not_set),
        restrictions=html.escape(profile.restrictions or none_value),
        notes=html.escape(profile.notes or "-"),
        language=language_display,
        timezone=timezone_display,
    )
