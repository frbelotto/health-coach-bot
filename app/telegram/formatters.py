from __future__ import annotations

import html
from datetime import datetime
from zoneinfo import ZoneInfo

from app.ai.models import MealAnalysisResult
from app.db import UserProfileRecord
from app.google_health.models import DailyHealthSummary
from app.i18n.service import I18nService


def _format_hm(minutes: int) -> str:
    """Format a minute count as 'Xh YYm' or 'Ym'."""
    total = max(int(minutes), 0)
    hours, rem = divmod(total, 60)
    if hours > 0:
        return f"{hours}h {rem:02d}m"
    return f"{rem}m"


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

    if result.coach_tip.strip():
        lines.append("\n" + i18n.msg("meal.coach_tip", tip=html.escape(result.coach_tip.strip())))

    lines.append(f"\n{i18n.msg('meal.refine_hint')}")
    return "\n".join(lines)


def format_post_save_daily_totals(
    summary: DailyHealthSummary,
    *,
    i18n: I18nService,
) -> str:
    """Format a compact single-line deterministic daily totals summary after saving an entry."""
    burned_part = (
        i18n.msg("meal.post_save_burned", burned=f"{summary.total_calories_kcal:.0f}")
        if summary.total_calories_kcal > 0
        else ""
    )
    return i18n.msg(
        "meal.post_save_today",
        calories=f"{summary.calories_consumed_kcal:.0f}",
        protein=f"{summary.protein_grams:.1f}",
        carbs=f"{summary.carbs_grams:.1f}",
        fat=f"{summary.fat_grams:.1f}",
        hydration=f"{summary.hydration_ml:.0f}",
        burned_part=burned_part,
    )


def format_daily_summary(
    summary: DailyHealthSummary,
    *,
    i18n: I18nService,
) -> str:
    """Format a DailyHealthSummary deterministically in localized Telegram HTML (0 LLM calls)."""
    lines: list[str] = [i18n.msg("today.header", date=html.escape(summary.day.isoformat()))]

    # Nutrition
    lines.append(f"\n{i18n.msg('today.section_nutrition')}")
    has_nutrition = (
        summary.calories_consumed_kcal > 0
        or summary.protein_grams > 0
        or summary.carbs_grams > 0
        or summary.fat_grams > 0
        or summary.fiber_grams > 0
        or bool(summary.meals)
    )
    if has_nutrition:
        lines.append(
            i18n.msg(
                "today.nutrition_line",
                calories=f"{summary.calories_consumed_kcal:.0f}",
                protein=f"{summary.protein_grams:.1f}",
                carbs=f"{summary.carbs_grams:.1f}",
                fat=f"{summary.fat_grams:.1f}",
                fiber=f"{summary.fiber_grams:.1f}",
            )
        )
        if summary.sugar_grams > 0 or summary.saturated_fat_grams > 0 or summary.sodium_mg > 0:
            lines.append(
                i18n.msg(
                    "today.nutrition_micros",
                    sugar=f"{summary.sugar_grams:.1f}",
                    sat_fat=f"{summary.saturated_fat_grams:.1f}",
                    sodium=f"{summary.sodium_mg:.0f}",
                )
            )
    else:
        lines.append(i18n.msg("today.nutrition_empty"))

    # Hydration
    lines.append(f"\n{i18n.msg('today.hydration_line', ml=f'{summary.hydration_ml:.0f}')}")

    # Energy and Activity
    lines.append(f"\n{i18n.msg('today.section_activity')}")
    if summary.total_calories_kcal > 0 and summary.active_calories_kcal > 0:
        lines.append(
            i18n.msg(
                "today.energy_burned_full",
                total=f"{summary.total_calories_kcal:.0f}",
                active=f"{summary.active_calories_kcal:.0f}",
            )
        )
    elif summary.total_calories_kcal > 0:
        lines.append(
            i18n.msg("today.energy_burned_total", total=f"{summary.total_calories_kcal:.0f}")
        )
    else:
        lines.append(
            i18n.msg("today.energy_burned_active", active=f"{summary.active_calories_kcal:.0f}")
        )

    if summary.calorie_balance_kcal is not None:
        sign = "+" if summary.calorie_balance_kcal > 0 else ""
        lines.append(
            i18n.msg(
                "today.calorie_balance",
                balance=f"{sign}{summary.calorie_balance_kcal:.0f}",
            )
        )

    lines.append(i18n.msg("today.steps_line", steps=f"{summary.steps:,}"))
    if summary.active_zone_minutes > 0:
        lines.append(i18n.msg("today.azm_line", total=str(summary.active_zone_minutes)))
    if summary.sedentary_minutes > 0:
        lines.append(i18n.msg("today.sedentary_line", duration=_format_hm(summary.sedentary_minutes)))

    # Sleep
    lines.append(f"\n{i18n.msg('today.section_sleep')}")
    if summary.sleep_sessions:
        for session in summary.sleep_sessions:
            detail_parts: list[str] = []
            if session.bedtime_local and session.wake_time_local:
                detail_parts.append(f"{session.bedtime_local}–{session.wake_time_local}")
            if session.efficiency_pct is not None:
                detail_parts.append(f"{session.efficiency_pct}%")
            if session.deep_minutes > 0:
                detail_parts.append(f"Deep {session.deep_minutes}m")
            if session.rem_minutes > 0:
                detail_parts.append(f"REM {session.rem_minutes}m")
            details = f" ({html.escape(', '.join(detail_parts))})" if detail_parts else ""
            lines.append(
                i18n.msg(
                    "today.sleep_line",
                    duration=_format_hm(session.total_minutes_asleep),
                    details=details,
                )
            )
    else:
        lines.append(i18n.msg("today.sleep_empty"))

    # Workouts
    lines.append(f"\n{i18n.msg('today.section_exercises')}")
    if summary.exercises:
        for ex in summary.exercises:
            ex_name = html.escape(ex.display_name or ex.exercise_type)
            extra_parts: list[str] = []
            if ex.calories_kcal is not None and ex.calories_kcal > 0:
                extra_parts.append(f"{ex.calories_kcal:.0f} kcal")
            if ex.avg_heart_rate_bpm is not None and ex.avg_heart_rate_bpm > 0:
                extra_parts.append(f"{ex.avg_heart_rate_bpm} bpm")
            if ex.distance_km is not None and ex.distance_km > 0:
                extra_parts.append(f"{ex.distance_km:.2f} km")
            extras = f" ({html.escape(' • '.join(extra_parts))})" if extra_parts else ""
            lines.append(
                i18n.msg(
                    "today.exercise_line",
                    name=ex_name,
                    duration=str(ex.duration_minutes),
                    extras=extras,
                )
            )
    else:
        lines.append(i18n.msg("today.exercises_empty"))

    # Body and Recovery (adaptive: omit completely when empty / ungranted)
    snap = summary.body_snapshot
    body_lines: list[str] = []

    weight_val = (
        summary.weight_kg
        if summary.weight_kg is not None
        else (snap.latest_weight_kg if snap else None)
    )
    if weight_val is not None:
        weight_extra_parts: list[str] = []
        if summary.weight_kg is None and snap and snap.latest_weight_date:
            weight_extra_parts.append(snap.latest_weight_date)
        if snap and snap.weight_7d_avg_kg is not None:
            weight_extra_parts.append(f"7d avg {snap.weight_7d_avg_kg:.1f} kg")
        if snap and snap.weight_30d_delta_kg is not None:
            weight_extra_parts.append(f"30d {snap.weight_30d_delta_kg:+.1f} kg")
        weight_extra = (
            f" ({html.escape(', '.join(weight_extra_parts))})" if weight_extra_parts else ""
        )
        body_lines.append(
            i18n.msg("today.weight_line", weight=f"{weight_val:.1f}", extra=weight_extra)
        )

    bf_val = (
        summary.body_fat_pct
        if summary.body_fat_pct is not None
        else (snap.latest_body_fat_pct if snap else None)
    )
    if bf_val is not None:
        bf_extra = (
            f" ({html.escape(snap.latest_body_fat_date)})"
            if summary.body_fat_pct is None and snap and snap.latest_body_fat_date
            else ""
        )
        body_lines.append(
            i18n.msg("today.body_fat_line", fat=f"{bf_val:.1f}", extra=bf_extra)
        )

    if snap and snap.bmi is not None:
        body_lines.append(i18n.msg("today.bmi_line", bmi=f"{snap.bmi:.1f}"))

    if summary.resting_heart_rate_bpm is not None:
        body_lines.append(i18n.msg("today.rhr_line", rhr=str(summary.resting_heart_rate_bpm)))

    if summary.hrv_ms is not None:
        body_lines.append(i18n.msg("today.hrv_line", hrv=f"{summary.hrv_ms:.1f}"))

    vo2_val = (
        summary.vo2_max
        if summary.vo2_max is not None
        else (snap.latest_vo2_max if snap else None)
    )
    if vo2_val is not None:
        vo2_display = f"{vo2_val:.1f}"
        if snap and snap.latest_cardio_fitness_level:
            vo2_display = f"{vo2_display} ({snap.latest_cardio_fitness_level})"
        body_lines.append(i18n.msg("today.vo2_line", vo2=html.escape(vo2_display)))

    if body_lines:
        lines.append(f"\n{i18n.msg('today.section_body')}")
        lines.extend(body_lines)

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
