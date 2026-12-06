from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.google_health.client import GoogleHealthAPIError, GoogleHealthClient
from app.google_health.models import (
    DailyHealthSummary,
    ExerciseSummary,
    SleepSummary,
    WeeklyHealthSummary,
)

logger = logging.getLogger(__name__)


def _civil_date_from_rollup(point: dict[str, Any]) -> date | None:
    civil = point.get("civilStartTime", {}).get("date")
    if not civil:
        return None
    try:
        return date(int(civil["year"]), int(civil["month"]), int(civil["day"]))
    except (KeyError, TypeError, ValueError):
        return None


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _parse_sleep_point(point: dict[str, Any], tz: ZoneInfo) -> SleepSummary | None:
    sleep = point.get("sleep") or {}
    interval = sleep.get("interval") or {}
    end_dt = _parse_iso_dt(interval.get("endTime"))
    start_dt = _parse_iso_dt(interval.get("startTime"))
    if not end_dt:
        return None

    local_end = end_dt.astimezone(tz)
    summary = sleep.get("summary") or {}
    minutes_asleep = int(summary.get("minutesAsleep") or 0)
    minutes_in_bed = int(summary.get("minutesInSleepPeriod") or 0)
    minutes_awake = int(summary.get("minutesAwake") or 0)

    if minutes_asleep == 0 and start_dt:
        minutes_in_bed = max(int((end_dt - start_dt).total_seconds() // 60), 0)
        minutes_asleep = minutes_in_bed

    stages = {s.get("type"): int(s.get("minutes") or 0) for s in summary.get("stagesSummary", [])}
    main_sleep = bool((sleep.get("metadata") or {}).get("mainSleep", True))

    return SleepSummary(
        date_label=local_end.date().isoformat(),
        total_minutes_asleep=minutes_asleep,
        minutes_in_bed=minutes_in_bed,
        deep_minutes=stages.get("DEEP", 0),
        rem_minutes=stages.get("REM", 0),
        light_minutes=stages.get("LIGHT", 0),
        awake_minutes=minutes_awake or stages.get("AWAKE", 0),
        main_sleep=main_sleep,
    )


def _parse_exercise_point(point: dict[str, Any], tz: ZoneInfo) -> ExerciseSummary | None:
    exercise = point.get("exercise") or {}
    interval = exercise.get("interval") or {}
    start_dt = _parse_iso_dt(interval.get("startTime"))
    end_dt = _parse_iso_dt(interval.get("endTime"))
    if not start_dt or not end_dt:
        return None

    local_start = start_dt.astimezone(tz)
    duration_min = max(int((end_dt - start_dt).total_seconds() // 60), 1)
    ex_type = str(exercise.get("exerciseType") or "EXERCISE").replace("_", " ").title()
    raw_display = exercise.get("displayName")
    display_name = str(raw_display).strip() or None if raw_display else None

    calories = None
    metrics = exercise.get("metricsSummary") or {}
    if isinstance(metrics.get("calories"), dict) and "kcal" in metrics["calories"]:
        calories = float(metrics["calories"]["kcal"])

    return ExerciseSummary(
        date_label=local_start.date().isoformat(),
        exercise_type=ex_type,
        display_name=display_name,
        duration_minutes=duration_min,
        calories_kcal=calories,
    )


async def _safe_daily_rollup(
    client: GoogleHealthClient,
    data_type: str,
    start_local: datetime,
    end_local: datetime,
) -> list[dict[str, Any]]:
    try:
        return await client.daily_rollup(data_type, start_local=start_local, end_local=end_local)
    except GoogleHealthAPIError as exc:
        logger.warning("Failed to query dailyRollUp (%s): %s", data_type, exc)
        return []


async def _safe_reconcile(
    client: GoogleHealthClient,
    data_type: str,
    filter_expr: str,
) -> list[dict[str, Any]]:
    try:
        return await client.reconcile(data_type, filter_expr=filter_expr, page_size=25)
    except GoogleHealthAPIError as exc:
        logger.warning("Failed to query reconcile (%s): %s", data_type, exc)
        return []


async def get_health_range_summary(
    client: GoogleHealthClient,
    *,
    start_date: date,
    end_date: date,
    tz: ZoneInfo,
) -> WeeklyHealthSummary:
    """Aggregate nutrition, hydration, steps, active calories, sleep, and exercise over [start_date, end_date]."""
    start_local = datetime.combine(start_date, time.min, tzinfo=tz)
    end_exclusive_date = end_date + timedelta(days=1)
    end_local = datetime.combine(end_exclusive_date, time.min, tzinfo=tz)

    start_str = start_date.isoformat()
    end_str = end_exclusive_date.isoformat()

    nutrition_task = _safe_daily_rollup(client, "nutrition-log", start_local, end_local)
    hydration_task = _safe_daily_rollup(client, "hydration-log", start_local, end_local)
    steps_task = _safe_daily_rollup(client, "steps", start_local, end_local)
    active_energy_task = _safe_daily_rollup(client, "active-energy-burned", start_local, end_local)
    sleep_task = _safe_reconcile(
        client,
        "sleep",
        f'sleep.interval.civil_end_time >= "{start_str}" AND sleep.interval.civil_end_time < "{end_str}"',
    )
    exercise_task = _safe_reconcile(
        client,
        "exercise",
        f'exercise.interval.civil_start_time >= "{start_str}" AND exercise.interval.civil_start_time < "{end_str}"',
    )

    (
        nutrition_points,
        hydration_points,
        steps_points,
        active_points,
        sleep_points,
        exercise_points,
    ) = await asyncio.gather(
        nutrition_task,
        hydration_task,
        steps_task,
        active_energy_task,
        sleep_task,
        exercise_task,
    )

    days_map: dict[date, DailyHealthSummary] = {}
    cur = start_date
    while cur <= end_date:
        days_map[cur] = DailyHealthSummary(day=cur)
        cur += timedelta(days=1)

    for p in nutrition_points:
        d = _civil_date_from_rollup(p)
        if d and d in days_map:
            n = p.get("nutritionLog") or {}
            days_map[d].calories_consumed_kcal = float((n.get("energy") or {}).get("kcalSum") or 0.0)
            days_map[d].carbs_grams = float((n.get("totalCarbohydrate") or {}).get("gramsSum") or 0.0)
            days_map[d].fat_grams = float((n.get("totalFat") or {}).get("gramsSum") or 0.0)
            for nut in n.get("nutrients") or []:
                nut_name = nut.get("nutrient")
                grams = float((nut.get("quantity") or {}).get("gramsSum") or 0.0)
                if nut_name == "PROTEIN":
                    days_map[d].protein_grams = grams
                elif nut_name == "DIETARY_FIBER":
                    days_map[d].fiber_grams = grams

    for p in hydration_points:
        d = _civil_date_from_rollup(p)
        if d and d in days_map:
            h = p.get("hydrationLog") or {}
            days_map[d].hydration_ml = float((h.get("amountConsumed") or {}).get("millilitersSum") or 0.0)

    for p in steps_points:
        d = _civil_date_from_rollup(p)
        if d and d in days_map:
            s = p.get("steps") or {}
            days_map[d].steps = int(s.get("countSum") or 0)

    for p in active_points:
        d = _civil_date_from_rollup(p)
        if d and d in days_map:
            a = p.get("activeEnergyBurned") or {}
            days_map[d].active_calories_kcal = float(a.get("kcalSum") or 0.0)

    for p in sleep_points:
        parsed = _parse_sleep_point(p, tz)
        if parsed:
            d = date.fromisoformat(parsed.date_label)
            if d in days_map:
                days_map[d].sleep_sessions.append(parsed)

    for p in exercise_points:
        parsed_ex = _parse_exercise_point(p, tz)
        if parsed_ex:
            d = date.fromisoformat(parsed_ex.date_label)
            if d in days_map:
                days_map[d].exercises.append(parsed_ex)

    ordered_days = [days_map[k] for k in sorted(days_map.keys())]
    n_days = max(len(ordered_days), 1)

    nutrition_days = [d for d in ordered_days if d.calories_consumed_kcal > 0]
    sleep_days = [
        sum(s.total_minutes_asleep for s in d.sleep_sessions)
        for d in ordered_days
        if d.sleep_sessions
    ]
    all_exercises = [ex for d in ordered_days for ex in d.exercises]

    return WeeklyHealthSummary(
        start_date=start_date,
        end_date=end_date,
        days=ordered_days,
        avg_calories_kcal=(
            round(sum(d.calories_consumed_kcal for d in nutrition_days) / len(nutrition_days), 1)
            if nutrition_days
            else 0.0
        ),
        avg_protein_grams=(
            round(sum(d.protein_grams for d in nutrition_days) / len(nutrition_days), 1)
            if nutrition_days
            else 0.0
        ),
        avg_hydration_ml=round(sum(d.hydration_ml for d in ordered_days) / n_days, 1),
        avg_steps=int(sum(d.steps for d in ordered_days) / n_days),
        avg_sleep_minutes=int(sum(sleep_days) / len(sleep_days)) if sleep_days else 0,
        total_exercises=len(all_exercises),
        total_exercise_minutes=sum(ex.duration_minutes for ex in all_exercises),
    )


async def get_daily_summary(
    client: GoogleHealthClient,
    *,
    target_date: date,
    tz: ZoneInfo,
) -> DailyHealthSummary:
    summary = await get_health_range_summary(
        client,
        start_date=target_date,
        end_date=target_date,
        tz=tz,
    )
    return summary.days[0]
