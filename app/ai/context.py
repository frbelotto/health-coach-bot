"""Prompt context formatters shared across meal analysis, Coach chat, and Strategy."""

from __future__ import annotations

from datetime import date, timedelta

from app.ai.history import RECENT_TIPS_PREFIX, STRATEGY_CONTEXT_PREFIX
from app.db import RecentCoachTip, UserProfileRecord
from app.google_health.models import DailyHealthSummary, MealLogSummary, WeeklyHealthSummary


def _compact_meal_bucket(meal_type: str, time_label: str) -> str:
    """Map Google Health mealType + local HH:MM into a short readable bucket."""
    mapping = {
        "BREAKFAST": "Breakfast",
        "LUNCH": "Lunch",
        "DINNER": "Dinner",
        "SNACK": "Snack",
    }
    label = mapping.get(meal_type.upper(), "")
    if label:
        return f"{label} ({time_label})"
    return time_label


def compact_7d_nutrition_history(
    parsed_meals: list[tuple[date, MealLogSummary]],
    *,
    target_date: date,
    max_chars: int = 1500,
) -> str:
    """Compact 7 days of parsed meal logs into ~300-400 tokens.

    Intent:
        Give meal analysis visibility into weekly eating patterns (including
        meals logged directly in Fitbit / Google Health outside the bot) while
        staying safely within BYOK free-tier TPM limits.

    Constraints:
        - Days ``-6`` to ``-2``: 1 compact daily summary line per day.
        - Yesterday and Today: meals grouped by date and meal bucket.
        - Hard-capped at ``max_chars``.
    """
    if not parsed_meals:
        return ""

    by_day: dict[date, list[MealLogSummary]] = {}
    start_day = target_date - timedelta(days=6)
    for day_d, meal in parsed_meals:
        if start_day <= day_d <= target_date:
            by_day.setdefault(day_d, []).append(meal)

    if not by_day:
        return ""

    lines: list[str] = ["7-Day Nutrition History (Google Health):"]
    yesterday = target_date - timedelta(days=1)

    for day_d in sorted(by_day):
        meals = sorted(by_day[day_d], key=lambda m: m.time_label)
        if day_d < yesterday:
            kcal = sum(m.calories_kcal for m in meals)
            prot = sum(m.protein_grams for m in meals)
            carbs = sum(m.carbs_grams for m in meals)
            fat = sum(m.fat_grams for m in meals)
            foods: list[str] = []
            for m in meals:
                short = m.food_name.strip()[:35]
                if short and short not in foods:
                    foods.append(short)
                if len(foods) >= 6:
                    break
            foods_str = ", ".join(foods)
            lines.append(
                f"- {day_d.isoformat()}: {kcal:.0f} kcal | P:{prot:.0f}g C:{carbs:.0f}g F:{fat:.0f}g"
                + (f" ({foods_str})" if foods_str else "")
            )
        else:
            day_tag = "Today" if day_d == target_date else "Yesterday"
            lines.append(f"- {day_tag} ({day_d.isoformat()}):")
            for m in meals:
                bucket = _compact_meal_bucket(m.meal_type, m.time_label)
                lines.append(
                    f"  * {bucket}: {m.food_name[:60]} — "
                    f"{m.calories_kcal:.0f} kcal (P:{m.protein_grams:.0f}g C:{m.carbs_grams:.0f}g F:{m.fat_grams:.0f}g)"
                )

    result = "\n".join(lines)
    if len(result) > max_chars:
        result = result[: max(max_chars - 3, 0)].rstrip() + "..."
    return result


def format_profile_for_prompt(profile: UserProfileRecord | None) -> str:
    """Format a user profile into a single compact line for Coach/summary prompts."""
    if not profile:
        return "No personal profile configured yet."
    return (
        f"Goal: {profile.goal or 'not set'} | "
        f"Preferences: {profile.dietary_preferences or 'not set'} | "
        f"Restrictions: {profile.restrictions or 'none'} | "
        f"Routine & Training: {profile.routine_and_training or 'not set'} | "
        f"Active Plan: {profile.active_plan or 'not set'} | "
        f"Notes: {profile.notes or '-'}"
    )


def format_recent_tips_for_prompt(tips: list[RecentCoachTip], *, header: str | None = None) -> str:
    """Format recent meal coach tips newest-first for short-term accountability memory."""
    lines = [header if header is not None else RECENT_TIPS_PREFIX]
    for tip in tips:
        meal_label = f" [{tip.meal_type}]" if tip.meal_type else ""
        lines.append(
            f"- {tip.created_at.date().isoformat()}{meal_label} {tip.summary_text[:50]}: "
            f"{tip.coach_tip}"
        )
    if header is None:
        lines.append("]")
    return "\n".join(lines)


def format_meal_coach_context(
    profile: UserProfileRecord | None,
    today_summary: DailyHealthSummary | None,
    *,
    recent_7d_nutrition: str | None = None,
    recent_tips: list[RecentCoachTip] | None = None,
) -> str:
    """Build a compact context block with profile, today's totals, and optional 7-day memory."""
    lines: list[str] = []

    if profile and any(
        [
            profile.goal.strip(),
            profile.dietary_preferences.strip(),
            profile.restrictions.strip(),
            profile.routine_and_training.strip(),
            profile.active_plan.strip(),
            profile.notes.strip(),
        ]
    ):
        lines.append("User profile:")
        if profile.goal.strip():
            lines.append(f"- Goal: {profile.goal.strip()}")
        if profile.dietary_preferences.strip():
            lines.append(f"- Dietary preferences: {profile.dietary_preferences.strip()}")
        if profile.restrictions.strip():
            lines.append(f"- Restrictions: {profile.restrictions.strip()}")
        if profile.routine_and_training.strip():
            lines.append(f"- Routine & training: {profile.routine_and_training.strip()}")
        if profile.active_plan.strip():
            lines.append(f"- Active plan & daily targets: {profile.active_plan.strip()}")
        if profile.notes.strip():
            lines.append(f"- Coach notes: {profile.notes.strip()}")

    if today_summary is not None:
        lines.append(
            f"Today so far ({today_summary.day.isoformat()}) before this entry: "
            f"{today_summary.calories_consumed_kcal:.0f} kcal consumed | "
            f"P:{today_summary.protein_grams:.1f}g C:{today_summary.carbs_grams:.1f}g "
            f"F:{today_summary.fat_grams:.1f}g Fiber:{today_summary.fiber_grams:.1f}g | "
            f"Water: {today_summary.hydration_ml:.0f} ml"
        )
        if today_summary.total_calories_kcal > 0:
            lines.append(
                f"- Total energy burned today so far: {today_summary.total_calories_kcal:.0f} kcal"
            )
        if today_summary.exercises:
            workout_labels = [
                f"{ex.display_name or ex.exercise_type} ({ex.duration_minutes} min)"
                for ex in today_summary.exercises
            ]
            lines.append(f"- Workouts today: {', '.join(workout_labels)}")

    if recent_7d_nutrition and recent_7d_nutrition.strip():
        lines.append(recent_7d_nutrition.strip())

    if recent_tips:
        lines.append(
            format_recent_tips_for_prompt(
                recent_tips[:5], header="Recent saved meal coach tips (newest first):"
            )
        )

    return "\n".join(lines)


def format_30d_strategy_telemetry(summary: WeeklyHealthSummary) -> str:
    """Compact 30-day Google Health telemetry into a concise digest for Strategy & Reality Check."""
    lines = [
        f"{STRATEGY_CONTEXT_PREFIX} ({summary.start_date.isoformat()} to {summary.end_date.isoformat()})",
        (
            f"- Averages: {summary.avg_calories_kcal:.0f} kcal/day | "
            f"Protein: {summary.avg_protein_grams:.1f} g/day | "
            f"Hydration: {summary.avg_hydration_ml:.0f} ml/day | "
            f"Steps: {summary.avg_steps:,}/day"
        ),
        (
            f"- Energy & Sleep: {summary.avg_total_calories_kcal:.0f} kcal burned/day | "
            f"Avg balance: {summary.avg_calorie_balance_kcal if summary.avg_calorie_balance_kcal is not None else 'n/a'} kcal | "
            f"Sleep: {summary.avg_sleep_minutes} min/night | "
            f"AZM: {summary.avg_active_zone_minutes} min/day"
        ),
        (
            f"- Workouts (30d): {summary.total_exercises} sessions "
            f"({summary.total_exercise_minutes} total min)"
        ),
    ]
    if summary.body_snapshot is not None:
        snap = summary.body_snapshot
        body_parts: list[str] = []
        if snap.latest_weight_kg is not None:
            body_parts.append(f"Weight={snap.latest_weight_kg:.1f}kg")
        if snap.weight_7d_avg_kg is not None:
            body_parts.append(f"7d_avg={snap.weight_7d_avg_kg:.1f}kg")
        if snap.weight_30d_delta_kg is not None:
            body_parts.append(f"30d_delta={snap.weight_30d_delta_kg:+.2f}kg")
        if snap.latest_body_fat_pct is not None:
            body_parts.append(f"BodyFat={snap.latest_body_fat_pct:.1f}%")
        if snap.bmi is not None:
            body_parts.append(f"BMI={snap.bmi:.1f}")
        if snap.latest_vo2_max is not None:
            body_parts.append(f"VO2max={snap.latest_vo2_max:.1f}")
        if body_parts:
            lines.append(f"- Body & Fitness: {', '.join(body_parts)}")
    if summary.avg_resting_heart_rate_bpm is not None or summary.avg_hrv_ms is not None:
        lines.append(
            f"- Recovery: RHR={summary.avg_resting_heart_rate_bpm or 'n/a'} bpm | "
            f"HRV={summary.avg_hrv_ms or 'n/a'} ms"
        )
    lines.append("]")
    return "\n".join(lines)
