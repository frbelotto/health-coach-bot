"""Concurrent Google Health API v4 summary and meal-context query helpers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.google_health.models import (
    DailyHealthSummary,
    MealLogSummary,
    WeeklyHealthSummary,
    parse_protobuf_duration_seconds,
)
from app.google_health.parsers import (
    apply_body_and_recovery,
    apply_hydration_rollup,
    apply_nutrition_rollup,
    apply_total_calories_rollup,
    civil_date_from_rollup,
    compute_calorie_balance,
    parse_exercise_point,
    parse_meal_log_point,
    parse_sleep_point,
)
from app.google_health.scoped import (
    GoogleHealthAPIError,
    GoogleHealthAuthError,
    ScopedGoogleHealthProtocol,
)

logger = logging.getLogger(__name__)

_ROLLUP_SPECS: tuple[tuple[str, str], ...] = (
    ("nutrition", "nutrition-log"),
    ("hydration", "hydration-log"),
    ("steps", "steps"),
    ("active_energy", "active-energy-burned"),
    ("total_calories", "total-calories"),
    ("azm", "active-zone-minutes"),
    ("sedentary", "sedentary-period"),
)


def _range_filter(field: str, start_str: str, end_str: str) -> str:
    return f'{field} >= "{start_str}" AND {field} < "{end_str}"'


async def _safe_query(
    label: str,
    data_type: str,
    coro: Awaitable[list[dict[str, Any]]],
    *,
    error_tracker: dict[str, GoogleHealthAPIError] | None = None,
    skipped_403: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Execute a single Google Health query, skipping 403 scopes and tracking other API errors."""
    try:
        return await coro
    except GoogleHealthAPIError as exc:
        if exc.status_code == 403:
            logger.info("Google Health scope not granted for %s; skipping gracefully.", data_type)
            if skipped_403 is not None:
                skipped_403.add(f"{label}:{data_type}")
        else:
            logger.warning("Failed to query %s (%s): %s", label, data_type, exc)
            if error_tracker is not None:
                error_tracker[f"{label}:{data_type}"] = exc
        return []


async def _safe_daily_rollup(
    client: ScopedGoogleHealthProtocol,
    data_type: str,
    start_local: datetime,
    end_local: datetime,
    *,
    error_tracker: dict[str, GoogleHealthAPIError] | None = None,
    skipped_403: set[str] | None = None,
) -> list[dict[str, Any]]:
    return await _safe_query(
        "rollup",
        data_type,
        client.daily_rollup(data_type, start_local=start_local, end_local=end_local),
        error_tracker=error_tracker,
        skipped_403=skipped_403,
    )


async def _safe_reconcile(
    client: ScopedGoogleHealthProtocol,
    data_type: str,
    filter_expr: str | None = None,
    *,
    page_size: int = 25,
    error_tracker: dict[str, GoogleHealthAPIError] | None = None,
    skipped_403: set[str] | None = None,
) -> list[dict[str, Any]]:
    return await _safe_query(
        "reconcile",
        data_type,
        client.reconcile(data_type, filter_expr=filter_expr, page_size=page_size),
        error_tracker=error_tracker,
        skipped_403=skipped_403,
    )


async def _gather_cancelling_on_auth_error(
    tasks: dict[str, Awaitable[list[dict[str, Any]]]],
) -> dict[str, list[dict[str, Any]]]:
    """Run health queries concurrently and cancel siblings immediately on error or cancellation."""
    if not tasks:
        return {}
    running: dict[str, asyncio.Task[list[dict[str, Any]]]] = {
        name: asyncio.create_task(coro)  # type: ignore[arg-type]
        for name, coro in tasks.items()
    }
    task_to_name = {task: name for name, task in running.items()}
    pending: set[asyncio.Task[list[dict[str, Any]]]] = set(running.values())
    results: dict[str, list[dict[str, Any]]] = {}
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_EXCEPTION)
            for task in done:
                results[task_to_name[task]] = task.result()
    finally:
        unfinished = [task for task in running.values() if not task.done()]
        for sibling in unfinished:
            sibling.cancel()
        if unfinished or len(results) < len(running):
            await asyncio.gather(*running.values(), return_exceptions=True)
    return results


async def get_health_range_summary(
    client: ScopedGoogleHealthProtocol,
    *,
    start_date: date,
    end_date: date,
    tz: ZoneInfo,
    include_meal_details: bool = False,
    include_body_lookback: bool = True,
) -> WeeklyHealthSummary:
    """Aggregate nutrition, hydration, activity, energy, sleep, exercise, body, and recovery metrics."""
    start_local = datetime.combine(start_date, time.min, tzinfo=tz)
    end_excl = end_date + timedelta(days=1)
    end_local = datetime.combine(end_excl, time.min, tzinfo=tz)
    start_str, end_str = start_date.isoformat(), end_excl.isoformat()
    lookback_str = min(start_date, end_date - timedelta(days=29)).isoformat()

    error_tracker: dict[str, GoogleHealthAPIError] = {}
    skipped_403: set[str] = set()
    kw: dict[str, Any] = {"error_tracker": error_tracker, "skipped_403": skipped_403}

    tasks: dict[str, Awaitable[list[dict[str, Any]]]] = {
        key: _safe_daily_rollup(client, dtype, start_local, end_local, **kw)
        for key, dtype in _ROLLUP_SPECS
    }
    reconcile_specs: list[tuple[str, str, str | None, int]] = [
        ("sleep", "sleep", _range_filter("sleep.interval.civil_end_time", start_str, end_str), 25),
        (
            "exercise",
            "exercise",
            _range_filter("exercise.interval.civil_start_time", start_str, end_str),
            25,
        ),
        (
            "rhr",
            "daily-resting-heart-rate",
            _range_filter("daily_resting_heart_rate.date", start_str, end_str),
            100,
        ),
        (
            "hrv",
            "daily-heart-rate-variability",
            _range_filter("daily_heart_rate_variability.date", start_str, end_str),
            100,
        ),
        (
            "vo2",
            "daily-vo2-max",
            _range_filter("daily_vo2_max.date", lookback_str, end_str),
            100,
        ),
    ]
    if include_meal_details:
        reconcile_specs.append(
            (
                "meal_details",
                "nutrition-log",
                _range_filter("nutrition_log.interval.civil_start_time", start_str, end_str),
                100,
            )
        )
    if include_body_lookback:
        reconcile_specs.extend(
            [
                (
                    "weight",
                    "weight",
                    _range_filter("weight.sample_time.civil_time", lookback_str, end_str),
                    100,
                ),
                (
                    "body_fat",
                    "body-fat",
                    _range_filter("body_fat.sample_time.civil_time", lookback_str, end_str),
                    100,
                ),
                ("height", "height", None, 1000),
            ]
        )
    for key, dtype, filt, page_size in reconcile_specs:
        tasks[key] = _safe_reconcile(client, dtype, filt, page_size=page_size, **kw)

    res = await _gather_cancelling_on_auth_error(tasks)
    attempted = len(tasks) - len(skipped_403)
    if attempted > 0 and len(error_tracker) == attempted:
        raise next(iter(error_tracker.values()))
    days_map = {
        start_date + timedelta(days=i): DailyHealthSummary(day=start_date + timedelta(days=i))
        for i in range((end_date - start_date).days + 1)
    }

    for p in res["nutrition"]:
        if (d := civil_date_from_rollup(p)) in days_map:
            apply_nutrition_rollup(days_map[d], p.get("nutritionLog") or {})
    for p in res["hydration"]:
        if (d := civil_date_from_rollup(p)) in days_map:
            apply_hydration_rollup(days_map[d], p.get("hydrationLog") or {})
    for p in res["steps"]:
        if (d := civil_date_from_rollup(p)) in days_map:
            days_map[d].steps = int((p.get("steps") or {}).get("countSum") or 0)
    for p in res["active_energy"]:
        if (d := civil_date_from_rollup(p)) in days_map:
            days_map[d].active_calories_kcal = float(
                (p.get("activeEnergyBurned") or {}).get("kcalSum") or 0.0
            )
    for p in res["total_calories"]:
        if (d := civil_date_from_rollup(p)) in days_map:
            apply_total_calories_rollup(days_map[d], p.get("totalCalories") or {})
    for p in res["azm"]:
        if (d := civil_date_from_rollup(p)) in days_map:
            azm = p.get("activeZoneMinutes") or {}
            fb, cd, pk = (
                int(azm.get("sumInFatBurnHeartZone") or 0),
                int(azm.get("sumInCardioHeartZone") or 0),
                int(azm.get("sumInPeakHeartZone") or 0),
            )
            days_map[d].azm_fat_burn, days_map[d].azm_cardio, days_map[d].azm_peak = fb, cd, pk
            days_map[d].active_zone_minutes = fb + cd + pk
    for p in res["sedentary"]:
        if (d := civil_date_from_rollup(p)) in days_map:
            sec = parse_protobuf_duration_seconds(
                (p.get("sedentaryPeriod") or {}).get("durationSum")
            )
            if sec and sec > 0:
                days_map[d].sedentary_minutes = int(round(sec / 60.0))

    for p in res["sleep"]:
        if (parsed := parse_sleep_point(p, tz)) and (
            d := date.fromisoformat(parsed.date_label)
        ) in days_map:
            days_map[d].sleep_sessions.append(parsed)
    for p in res["exercise"]:
        if (parsed_ex := parse_exercise_point(p, tz)) and (
            d := date.fromisoformat(parsed_ex.date_label)
        ) in days_map:
            days_map[d].exercises.append(parsed_ex)
    for p in res.get("meal_details", []):
        if (parsed_meal := parse_meal_log_point(p, tz)) and parsed_meal[0] in days_map:
            days_map[parsed_meal[0]].meals.append(parsed_meal[1])

    body_snapshot = apply_body_and_recovery(days_map, end_date, tz, res)
    for day_summary in days_map.values():
        if day_summary.meals:
            day_summary.meals.sort(key=lambda m: m.time_label)
        compute_calorie_balance(day_summary)

    ordered = [days_map[k] for k in sorted(days_map)]
    n_days = max(len(ordered), 1)
    nut_days = [d for d in ordered if d.calories_consumed_kcal > 0]
    tc_days = [d for d in ordered if d.total_calories_kcal > 0]
    bal_days = [d.calorie_balance_kcal for d in ordered if d.calorie_balance_kcal is not None]
    rhr_vals = [d.resting_heart_rate_bpm for d in ordered if d.resting_heart_rate_bpm is not None]
    hrv_vals = [d.hrv_ms for d in ordered if d.hrv_ms is not None]
    sleep_mins = [
        sum(s.total_minutes_asleep for s in d.sleep_sessions) for d in ordered if d.sleep_sessions
    ]
    exercises = [ex for d in ordered for ex in d.exercises]

    return WeeklyHealthSummary(
        start_date=start_date,
        end_date=end_date,
        days=ordered,
        avg_calories_kcal=round(sum(d.calories_consumed_kcal for d in nut_days) / len(nut_days), 1)
        if nut_days
        else 0.0,
        avg_protein_grams=round(sum(d.protein_grams for d in nut_days) / len(nut_days), 1)
        if nut_days
        else 0.0,
        avg_hydration_ml=round(sum(d.hydration_ml for d in ordered) / n_days, 1),
        avg_steps=int(sum(d.steps for d in ordered) / n_days),
        avg_sleep_minutes=int(sum(sleep_mins) / len(sleep_mins)) if sleep_mins else 0,
        total_exercises=len(exercises),
        total_exercise_minutes=sum(ex.duration_minutes for ex in exercises),
        avg_total_calories_kcal=round(sum(d.total_calories_kcal for d in tc_days) / len(tc_days), 1)
        if tc_days
        else 0.0,
        avg_calorie_balance_kcal=round(sum(bal_days) / len(bal_days), 1) if bal_days else None,
        avg_active_zone_minutes=int(sum(d.active_zone_minutes for d in ordered) / n_days),
        avg_sedentary_minutes=int(sum(d.sedentary_minutes for d in ordered) / n_days),
        avg_resting_heart_rate_bpm=round(sum(rhr_vals) / len(rhr_vals), 1) if rhr_vals else None,
        avg_hrv_ms=round(sum(hrv_vals) / len(hrv_vals), 1) if hrv_vals else None,
        body_snapshot=body_snapshot,
    )


async def get_daily_summary(
    client: ScopedGoogleHealthProtocol,
    *,
    target_date: date,
    tz: ZoneInfo,
    include_meal_details: bool = True,
    include_body_lookback: bool = True,
) -> DailyHealthSummary:
    summary = await get_health_range_summary(
        client,
        start_date=target_date,
        end_date=target_date,
        tz=tz,
        include_meal_details=include_meal_details,
        include_body_lookback=include_body_lookback,
    )
    day_summary = summary.days[0]
    day_summary.body_snapshot = summary.body_snapshot
    return day_summary


async def get_meal_context_bundle(
    client: ScopedGoogleHealthProtocol,
    *,
    target_date: date,
    tz: ZoneInfo,
    include_7d_history: bool = False,
) -> tuple[DailyHealthSummary | None, list[tuple[date, MealLogSummary]] | None]:
    """Fetch today's lightweight meal context and optional parsed 7-day nutrition logs.

    Constraints:
        - Never raises on Google Health auth or API errors; degrades gracefully
          to ``(None, None)``.
    """
    start_local = datetime.combine(target_date, time.min, tzinfo=tz)
    end_excl = target_date + timedelta(days=1)
    end_local = datetime.combine(end_excl, time.min, tzinfo=tz)
    start_str, end_str = target_date.isoformat(), end_excl.isoformat()

    tasks: dict[str, Awaitable[list[dict[str, Any]]]] = {
        "nutrition": _safe_daily_rollup(client, "nutrition-log", start_local, end_local),
        "hydration": _safe_daily_rollup(client, "hydration-log", start_local, end_local),
        "total_calories": _safe_daily_rollup(client, "total-calories", start_local, end_local),
        "exercise": _safe_reconcile(
            client,
            "exercise",
            _range_filter("exercise.interval.civil_start_time", start_str, end_str),
        ),
    }
    if include_7d_history:
        start_7d_str = (target_date - timedelta(days=6)).isoformat()
        tasks["history"] = _safe_reconcile(
            client,
            "nutrition-log",
            _range_filter("nutrition_log.interval.civil_start_time", start_7d_str, end_str),
            page_size=1000,
        )

    try:
        results = await _gather_cancelling_on_auth_error(tasks)
    except (GoogleHealthAuthError, GoogleHealthAPIError) as exc:
        logger.info("Skipping Google Health meal context fetch: %s", exc)
        return None, None
    except Exception as exc:
        logger.warning("Unexpected error fetching Google Health meal context: %s", exc)
        return None, None

    summary = DailyHealthSummary(day=target_date)
    for p in results["nutrition"]:
        if civil_date_from_rollup(p) == target_date:
            apply_nutrition_rollup(summary, p.get("nutritionLog") or {})
    for p in results["hydration"]:
        if civil_date_from_rollup(p) == target_date:
            apply_hydration_rollup(summary, p.get("hydrationLog") or {})
    for p in results["total_calories"]:
        if civil_date_from_rollup(p) == target_date:
            apply_total_calories_rollup(summary, p.get("totalCalories") or {})
    for p in results["exercise"]:
        if (parsed_ex := parse_exercise_point(p, tz)) and parsed_ex.date_label == start_str:
            summary.exercises.append(parsed_ex)

    compute_calorie_balance(summary)
    parsed_7d: list[tuple[date, MealLogSummary]] | None = None
    if include_7d_history:
        start_7d = target_date - timedelta(days=6)
        parsed_7d = [
            parsed
            for p in results.get("history", [])
            if (parsed := parse_meal_log_point(p, tz)) is not None
            and start_7d <= parsed[0] <= target_date
        ]
    return summary, parsed_7d


async def get_today_meal_context(
    client: ScopedGoogleHealthProtocol,
    *,
    target_date: date,
    tz: ZoneInfo,
) -> DailyHealthSummary | None:
    """Lightweight 4-call context fetch (nutrition, hydration, total calories, workouts) that never fails."""
    summary, _ = await get_meal_context_bundle(
        client,
        target_date=target_date,
        tz=tz,
        include_7d_history=False,
    )
    return summary
