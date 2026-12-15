from __future__ import annotations

import html
from datetime import datetime
from zoneinfo import ZoneInfo

from app.ai.models import MealAnalysisResult
from app.ai.personas import CoachBehaviorConfig, CoachPersona
from app.config import Settings
from app.db import UserProfileRecord, UserRecord
from app.google_health.models import DailyHealthSummary
from app.i18n.service import I18nService, UserI18nView

I18nLike = I18nService | UserI18nView


def _format_hm(minutes: int) -> str:
    """Format a minute count as 'Xh YYm' or 'Ym'."""
    hours, rem = divmod(max(int(minutes), 0), 60)
    return f"{hours}h {rem:02d}m" if hours > 0 else f"{rem}m"


def format_meal_preview(
    result: MealAnalysisResult,
    *,
    granularity_mode: str,
    tz: ZoneInfo,
    i18n: I18nLike,
    show_life_impact: bool = False,
) -> str:
    """Format the detailed meal/hydration preview in localized Telegram-safe HTML."""
    consumed_dt = result.parsed_consumed_at(datetime.now(tz))
    consumed_dt = (
        consumed_dt.replace(tzinfo=tz) if consumed_dt.tzinfo is None else consumed_dt.astimezone(tz)
    )

    meal_label = i18n.msg(f"meal.types.{result.meal_type.value}")
    granularity_label = i18n.msg(
        "meal.mode_separated" if granularity_mode == "separated" else "meal.mode_grouped"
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
                f"{idx}. <b>{html.escape(item.name)}</b> ({html.escape(item.portion_description)})\n   • {macros}"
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
        lines.extend(
            f"   • {html.escape(h.beverage_name)}: {h.milliliters:.0f} ml" for h in result.hydration
        )

    if result.confidence_note:
        lines.append(f"\n💡 <i>{html.escape(result.confidence_note)}</i>")

    if result.coach_tip.strip():
        lines.append("\n" + i18n.msg("meal.coach_tip", tip=html.escape(result.coach_tip.strip())))

    if show_life_impact and result.items and result.life_impact_minutes is not None:
        minutes = result.life_impact_minutes
        delta = f"{minutes:+d}" if minutes != 0 else "0"
        lines.append(i18n.msg("meal.life_impact", delta=delta))

    lines.append(f"\n{i18n.msg('meal.refine_hint')}")
    return "\n".join(lines)


def format_post_save_daily_totals(summary: DailyHealthSummary, *, i18n: I18nLike) -> str:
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


def _format_body_lines(summary: DailyHealthSummary, i18n: I18nLike) -> list[str]:
    snap = summary.body_snapshot
    body_lines: list[str] = []

    weight_val = (
        summary.weight_kg
        if summary.weight_kg is not None
        else (snap.latest_weight_kg if snap else None)
    )
    if weight_val is not None:
        extras: list[str] = []
        if summary.weight_kg is None and snap and snap.latest_weight_date:
            extras.append(snap.latest_weight_date)
        if snap and snap.weight_7d_avg_kg is not None:
            extras.append(f"7d avg {snap.weight_7d_avg_kg:.1f} kg")
        if snap and snap.weight_30d_delta_kg is not None:
            extras.append(f"30d {snap.weight_30d_delta_kg:+.1f} kg")
        extra_str = f" ({html.escape(', '.join(extras))})" if extras else ""
        body_lines.append(
            i18n.msg("today.weight_line", weight=f"{weight_val:.1f}", extra=extra_str)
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
        body_lines.append(i18n.msg("today.body_fat_line", fat=f"{bf_val:.1f}", extra=bf_extra))

    if snap and snap.bmi is not None:
        body_lines.append(i18n.msg("today.bmi_line", bmi=f"{snap.bmi:.1f}"))
    if summary.resting_heart_rate_bpm is not None:
        body_lines.append(i18n.msg("today.rhr_line", rhr=str(summary.resting_heart_rate_bpm)))
    if summary.hrv_ms is not None:
        body_lines.append(i18n.msg("today.hrv_line", hrv=f"{summary.hrv_ms:.1f}"))

    vo2_val = (
        summary.vo2_max if summary.vo2_max is not None else (snap.latest_vo2_max if snap else None)
    )
    if vo2_val is not None:
        vo2_display = f"{vo2_val:.1f}" + (
            f" ({snap.latest_cardio_fitness_level})"
            if snap and snap.latest_cardio_fitness_level
            else ""
        )
        body_lines.append(i18n.msg("today.vo2_line", vo2=html.escape(vo2_display)))

    return body_lines


def format_daily_summary(summary: DailyHealthSummary, *, i18n: I18nLike) -> str:
    """Format a DailyHealthSummary deterministically in localized Telegram HTML (0 LLM calls)."""
    lines: list[str] = [i18n.msg("today.header", date=html.escape(summary.day.isoformat()))]

    lines.append(f"\n{i18n.msg('today.section_nutrition')}")
    if any(
        [
            summary.calories_consumed_kcal > 0,
            summary.protein_grams > 0,
            summary.carbs_grams > 0,
            summary.fat_grams > 0,
            summary.fiber_grams > 0,
            summary.meals,
        ]
    ):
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

    lines.append(f"\n{i18n.msg('today.hydration_line', ml=f'{summary.hydration_ml:.0f}')}")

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
            i18n.msg("today.calorie_balance", balance=f"{sign}{summary.calorie_balance_kcal:.0f}")
        )

    lines.append(i18n.msg("today.steps_line", steps=f"{summary.steps:,}"))
    if summary.active_zone_minutes > 0:
        lines.append(i18n.msg("today.azm_line", total=str(summary.active_zone_minutes)))
    if summary.sedentary_minutes > 0:
        lines.append(
            i18n.msg("today.sedentary_line", duration=_format_hm(summary.sedentary_minutes))
        )

    lines.append(f"\n{i18n.msg('today.section_sleep')}")
    if summary.sleep_sessions:
        for s in summary.sleep_sessions:
            parts = [
                p
                for p in (
                    f"{s.bedtime_local}–{s.wake_time_local}"
                    if s.bedtime_local and s.wake_time_local
                    else None,
                    f"{s.efficiency_pct}%" if s.efficiency_pct is not None else None,
                    f"Deep {s.deep_minutes}m" if s.deep_minutes > 0 else None,
                    f"REM {s.rem_minutes}m" if s.rem_minutes > 0 else None,
                )
                if p
            ]
            details = f" ({html.escape(', '.join(parts))})" if parts else ""
            lines.append(
                i18n.msg(
                    "today.sleep_line", duration=_format_hm(s.total_minutes_asleep), details=details
                )
            )
    else:
        lines.append(i18n.msg("today.sleep_empty"))

    lines.append(f"\n{i18n.msg('today.section_exercises')}")
    if summary.exercises:
        for ex in summary.exercises:
            extras_list = [
                p
                for p in (
                    f"{ex.calories_kcal:.0f} kcal"
                    if ex.calories_kcal and ex.calories_kcal > 0
                    else None,
                    f"{ex.avg_heart_rate_bpm} bpm"
                    if ex.avg_heart_rate_bpm and ex.avg_heart_rate_bpm > 0
                    else None,
                    f"{ex.distance_km:.2f} km" if ex.distance_km and ex.distance_km > 0 else None,
                )
                if p
            ]
            extras = f" ({html.escape(' • '.join(extras_list))})" if extras_list else ""
            lines.append(
                i18n.msg(
                    "today.exercise_line",
                    name=html.escape(ex.display_name or ex.exercise_type),
                    duration=str(ex.duration_minutes),
                    extras=extras,
                )
            )
    else:
        lines.append(i18n.msg("today.exercises_empty"))

    if body_lines := _format_body_lines(summary, i18n):
        lines.append(f"\n{i18n.msg('today.section_body')}")
        lines.extend(body_lines)

    return "\n".join(lines)


def format_weekly_schedule_label(
    user: UserRecord | None,
    _settings: Settings | None = None,
    *,
    i18n: I18nLike,
) -> tuple[str, str] | None:
    """Return localized (day_label, HH:MM) for a user's configured weekly summary schedule."""
    if (
        user is None
        or user.weekly_summary_day_of_week is None
        or user.weekly_summary_hour is None
        or user.weekly_summary_minute is None
    ):
        return None
    return (
        i18n.button(f"day_{user.weekly_summary_day_of_week}"),
        f"{user.weekly_summary_hour:02d}:{user.weekly_summary_minute:02d}",
    )


def format_coach_style_summary(user: UserRecord | None, *, i18n: I18nLike) -> str:
    """Format a compact 1-line Coach Style summary for /profile Account Settings."""
    cfg = CoachBehaviorConfig.from_user(user)
    persona_label = i18n.button(f"persona_{cfg.persona.value}")
    badges: list[str] = []
    if cfg.history_feedback_enabled:
        badges.append(i18n.msg("coach_style.summary_badge_history"))
    if cfg.life_impact_enabled:
        badges.append(i18n.msg("coach_style.summary_badge_heni"))
    if badges:
        return f"{persona_label} ({', '.join(badges)})"
    return persona_label


def format_coach_style_menu(
    user: UserRecord | None,
    *,
    i18n: I18nLike,
    switched: bool = False,
) -> str:
    """Format the /profile -> Coach Style submenu in localized Telegram HTML."""
    cfg = CoachBehaviorConfig.from_user(user)
    persona_label = i18n.button(f"persona_{cfg.persona.value}")
    persona_desc = i18n.msg(f"coach_style.desc.{cfg.persona.value}")
    custom_line = (
        i18n.msg("coach_style.custom_line", custom_prompt=html.escape(cfg.custom_prompt))
        if cfg.persona == CoachPersona.CUSTOM and cfg.custom_prompt
        else ""
    )
    history_status = (
        i18n.msg("coach_style.status_on")
        if cfg.history_feedback_enabled
        else i18n.msg("coach_style.status_off")
    )
    heni_status = (
        i18n.msg("coach_style.status_on")
        if cfg.life_impact_enabled
        else i18n.msg("coach_style.status_off")
    )
    notice = i18n.msg("coach_style.switched_notice") if switched else ""
    return i18n.msg(
        "coach_style.menu_header",
        persona_label=html.escape(persona_label),
        persona_desc=html.escape(persona_desc),
        custom_line=custom_line,
        history_status=html.escape(history_status),
        heni_status=html.escape(heni_status),
        notice=notice,
    )


def format_profile(
    profile: UserProfileRecord | None,
    *,
    i18n: I18nLike,
    user: UserRecord | None = None,
    settings: Settings | None = None,
    llm_provider_label: str | None = None,
    has_oauth: bool | None = None,
) -> str:
    """Format the user's personal profile and account settings in localized Telegram HTML."""
    has_any_profile_field = bool(
        profile
        and any(
            [
                profile.goal.strip(),
                profile.dietary_preferences.strip(),
                profile.restrictions.strip(),
                profile.routine_and_training.strip(),
                profile.active_plan.strip(),
                profile.notes.strip(),
            ]
        )
    )
    if not has_any_profile_field or profile is None:
        base_block = i18n.msg("profile.empty")
    else:
        not_set, none_value = i18n.msg("profile.not_set"), i18n.msg("profile.none_value")
        base_block = i18n.msg(
            "profile.filled",
            goal=html.escape(profile.goal or not_set),
            preferences=html.escape(profile.dietary_preferences or not_set),
            restrictions=html.escape(profile.restrictions or none_value),
            routine=html.escape(profile.routine_and_training or not_set),
            active_plan=html.escape(profile.active_plan or not_set),
            notes=html.escape(profile.notes or "-"),
        )

    language_display = html.escape(f"{i18n.language_name} ({i18n.language_code})")
    timezone_display = html.escape(i18n.iana_timezone)
    coach_style_display = html.escape(format_coach_style_summary(user, i18n=i18n))
    schedule = format_weekly_schedule_label(user, settings, i18n=i18n)
    if schedule is None:
        weekly_status = html.escape(i18n.msg("profile.weekly_not_set"))
    else:
        day_label, time_str = schedule
        weekly_enabled = user.weekly_summary_enabled if user is not None else False
        weekly_key = "profile.weekly_on_label" if weekly_enabled else "profile.weekly_off_label"
        weekly_status = i18n.msg(weekly_key, day=html.escape(day_label), time=time_str)

    llm_status = (
        html.escape(llm_provider_label) if llm_provider_label else i18n.msg("profile.llm_not_set")
    )
    oauth_status = (
        i18n.msg("profile.oauth_connected") if has_oauth else i18n.msg("profile.oauth_disconnected")
    )

    account_block = i18n.msg(
        "profile.account_summary",
        language=language_display,
        timezone=timezone_display,
        coach_style=coach_style_display,
        weekly_status=weekly_status,
        llm_status=llm_status,
        oauth_status=oauth_status,
    )
    return f"{base_block}\n\n{i18n.msg('profile.account_header')}\n{account_block}"
