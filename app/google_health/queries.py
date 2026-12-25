from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.google_health.client import (
    GoogleHealthAPIError,
    GoogleHealthAuthError,
    ScopedGoogleHealthProtocol,
)
from app.google_health.models import (
    BodyMetricsSnapshot,
    DailyHealthSummary,
    ExerciseSummary,
    MealLogSummary,
    SleepSummary,
    WeeklyHealthSummary,
    parse_protobuf_duration_seconds,
)

logger = logging.getLogger(__name__)


def _opt_int(val: Any) -> int | None:
    if val is None:
        return None
    try:
        return int(val)
    except TypeError, ValueError:
        return None


def _opt_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except TypeError, ValueError:
        return None


def _range_filter(field: str, start_str: str, end_str: str) -> str:
    return f'{field} >= "{start_str}" AND {field} < "{end_str}"'


def _parse_date_dict(raw: dict[str, Any] | None) -> date | None:
    if not raw or not isinstance(raw, dict):
        return None
    try:
        return date(int(raw["year"]), int(raw["month"]), int(raw["day"]))
    except KeyError, TypeError, ValueError:
        return None


def _civil_date_from_rollup(point: dict[str, Any]) -> date | None:
    return _parse_date_dict((point.get("civilStartTime") or {}).get("date"))


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _parse_civil_datetime_dict(civil: dict[str, Any] | None, tz: ZoneInfo) -> datetime | None:
    if not civil or not isinstance(civil, dict):
        return None
    d = _parse_date_dict(civil.get("date"))
    if not d:
        return None
    t = civil.get("time") or {}
    return datetime.combine(
        d,
        time(
            _opt_int(t.get("hours")) or 0,
            _opt_int(t.get("minutes")) or 0,
            _opt_int(t.get("seconds")) or 0,
        ),
        tzinfo=tz,
    )


def _parse_sample_local_dt(sample_time: dict[str, Any] | None, tz: ZoneInfo) -> datetime | None:
    if not sample_time or not isinstance(sample_time, dict):
        return None
    civil = _parse_civil_datetime_dict(sample_time.get("civilTime"), tz)
    if civil is not None:
        return civil
    physical = _parse_iso_dt(sample_time.get("physicalTime"))
    return physical.astimezone(tz) if physical else None


def _extract_nutrients(nutrients: list[dict[str, Any]] | None, qty_key: str) -> dict[str, float]:
    out = {"protein": 0.0, "fiber": 0.0, "sugar": 0.0, "saturated_fat": 0.0, "sodium_mg": 0.0}
    mapping = {
        "PROTEIN": "protein",
        "DIETARY_FIBER": "fiber",
        "SUGAR": "sugar",
        "SATURATED_FAT": "saturated_fat",
    }
    for nut in nutrients or []:
        name = nut.get("nutrient")
        grams = float((nut.get("quantity") or {}).get(qty_key) or 0.0)
        if name in mapping:
            out[mapping[name]] = grams
        elif name == "SODIUM":
            out["sodium_mg"] = round(grams * 1000.0, 1)
    return out


def _apply_nutrition_rollup(day: DailyHealthSummary, n: dict[str, Any]) -> None:
    nut = _extract_nutrients(n.get("nutrients"), "gramsSum")
    day.calories_consumed_kcal = float((n.get("energy") or {}).get("kcalSum") or 0.0)
    day.carbs_grams = float((n.get("totalCarbohydrate") or {}).get("gramsSum") or 0.0)
    day.fat_grams = float((n.get("totalFat") or {}).get("gramsSum") or 0.0)
    day.protein_grams = nut["protein"]
    day.fiber_grams = nut["fiber"]
    day.sugar_grams = nut["sugar"]
    day.saturated_fat_grams = nut["saturated_fat"]
    day.sodium_mg = nut["sodium_mg"]


def _apply_hydration_rollup(day: DailyHealthSummary, h: dict[str, Any]) -> None:
    day.hydration_ml = float((h.get("amountConsumed") or {}).get("millilitersSum") or 0.0)


def _apply_total_calories_rollup(day: DailyHealthSummary, tc: dict[str, Any]) -> None:
    day.total_calories_kcal = round(float(tc.get("kcalSum") or 0.0), 1)


def _compute_calorie_balance(day: DailyHealthSummary) -> None:
    if day.total_calories_kcal > 0 and day.calories_consumed_kcal > 0:
        day.calorie_balance_kcal = round(day.calories_consumed_kcal - day.total_calories_kcal, 1)


def _parse_sleep_point(point: dict[str, Any], tz: ZoneInfo) -> SleepSummary | None:
    sleep = point.get("sleep") or {}
    interval = sleep.get("interval") or {}
    end_dt = _parse_iso_dt(interval.get("endTime"))
    start_dt = _parse_iso_dt(interval.get("startTime"))
    local_end = _parse_civil_datetime_dict(interval.get("civilEndTime"), tz) or (
        end_dt.astimezone(tz) if end_dt else None
    )
    if not local_end:
        return None
    local_start = _parse_civil_datetime_dict(interval.get("civilStartTime"), tz) or (
        start_dt.astimezone(tz) if start_dt else None
    )

    summary = sleep.get("summary") or {}
    minutes_asleep = int(summary.get("minutesAsleep") or 0)
    minutes_in_bed = int(summary.get("minutesInSleepPeriod") or 0)
    minutes_awake = int(summary.get("minutesAwake") or 0)

    if minutes_asleep == 0 and start_dt and end_dt:
        minutes_in_bed = max(int((end_dt - start_dt).total_seconds() // 60), 0)
        minutes_asleep = minutes_in_bed

    stages = {s.get("type"): int(s.get("minutes") or 0) for s in summary.get("stagesSummary", [])}
    efficiency_pct = (
        min(max(round(minutes_asleep * 100 / minutes_in_bed), 0), 100)
        if minutes_in_bed > 0
        else None
    )
    return SleepSummary(
        date_label=local_end.date().isoformat(),
        total_minutes_asleep=minutes_asleep,
        minutes_in_bed=minutes_in_bed,
        deep_minutes=stages.get("DEEP", 0),
        rem_minutes=stages.get("REM", 0),
        light_minutes=stages.get("LIGHT", 0),
        awake_minutes=minutes_awake or stages.get("AWAKE", 0),
        main_sleep=bool((sleep.get("metadata") or {}).get("mainSleep", True)),
        bedtime_local=local_start.strftime("%H:%M") if local_start else None,
        wake_time_local=local_end.strftime("%H:%M"),
        efficiency_pct=efficiency_pct,
    )


def _parse_exercise_point(point: dict[str, Any], tz: ZoneInfo) -> ExerciseSummary | None:
    exercise = point.get("exercise") or {}
    interval = exercise.get("interval") or {}
    start_dt, end_dt = (
        _parse_iso_dt(interval.get("startTime")),
        _parse_iso_dt(interval.get("endTime")),
    )
    local_start = _parse_civil_datetime_dict(interval.get("civilStartTime"), tz) or (
        start_dt.astimezone(tz) if start_dt else None
    )
    if not local_start or not start_dt or not end_dt:
        return None

    metrics = exercise.get("metricsSummary") or {}
    calories = _opt_float(metrics.get("caloriesKcal"))
    if (
        calories is None
        and isinstance(metrics.get("calories"), dict)
        and "kcal" in metrics["calories"]
    ):
        calories = _opt_float(metrics["calories"]["kcal"])

    active_sec = parse_protobuf_duration_seconds(exercise.get("activeDuration"))
    dist_mm = _opt_float(metrics.get("distanceMillimeters"))
    raw_display, raw_notes = exercise.get("displayName"), exercise.get("notes")
    return ExerciseSummary(
        date_label=local_start.date().isoformat(),
        exercise_type=str(exercise.get("exerciseType") or "EXERCISE").replace("_", " ").title(),
        display_name=str(raw_display).strip() or None if raw_display else None,
        duration_minutes=max(int((end_dt - start_dt).total_seconds() // 60), 1),
        calories_kcal=calories,
        active_duration_minutes=max(int(round(active_sec / 60.0)), 1)
        if active_sec and active_sec > 0
        else None,
        distance_km=round(dist_mm / 1_000_000.0, 2) if dist_mm and dist_mm > 0 else None,
        avg_heart_rate_bpm=_opt_int(metrics.get("averageHeartRateBeatsPerMinute")),
        active_zone_minutes=_opt_int(metrics.get("activeZoneMinutes")),
        notes=str(raw_notes).strip() or None if raw_notes else None,
    )


def _parse_meal_log_point(
    point: dict[str, Any], tz: ZoneInfo
) -> tuple[date, MealLogSummary] | None:
    nl = point.get("nutritionLog") or {}
    interval = nl.get("interval") or {}
    local_start = _parse_civil_datetime_dict(interval.get("civilStartTime"), tz)
    if local_start is None:
        start_dt = _parse_iso_dt(interval.get("startTime"))
        local_start = start_dt.astimezone(tz) if start_dt else None
    if not local_start:
        return None
    nut = _extract_nutrients(nl.get("nutrients"), "grams")
    return (
        local_start.date(),
        MealLogSummary(
            time_label=local_start.strftime("%H:%M"),
            meal_type=str(nl.get("mealType") or "MEAL_TYPE_UNSPECIFIED"),
            food_name=str(nl.get("foodDisplayName") or "Meal"),
            calories_kcal=round(float((nl.get("energy") or {}).get("kcal") or 0.0), 1),
            protein_grams=round(nut["protein"], 1),
            carbs_grams=round(float((nl.get("totalCarbohydrate") or {}).get("grams") or 0.0), 1),
            fat_grams=round(float((nl.get("totalFat") or {}).get("grams") or 0.0), 1),
            fiber_grams=round(nut["fiber"], 1),
            sugar_grams=round(nut["sugar"], 1),
            sodium_mg=nut["sodium_mg"],
            saturated_fat_grams=round(nut["saturated_fat"], 1),
        ),
    )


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


def _apply_body_and_recovery(
    days_map: dict[date, DailyHealthSummary],
    end_date: date,
    tz: ZoneInfo,
    res: dict[str, list[dict[str, Any]]],
) -> BodyMetricsSnapshot | None:
    for p in res["rhr"]:
        rhr = p.get("dailyRestingHeartRate") or {}
        d, bpm = _parse_date_dict(rhr.get("date")), _opt_int(rhr.get("beatsPerMinute"))
        if d in days_map and bpm is not None:
            days_map[d].resting_heart_rate_bpm = bpm

    for p in res["hrv"]:
        hrv = p.get("dailyHeartRateVariability") or {}
        d, val = (
            _parse_date_dict(hrv.get("date")),
            _opt_float(hrv.get("averageHeartRateVariabilityMilliseconds")),
        )
        if d in days_map and val is not None:
            days_map[d].hrv_ms = round(val, 1)

    vo2_entries: list[tuple[date, float, str | None]] = []
    for p in res["vo2"]:
        vo2 = p.get("dailyVo2Max") or p.get("dailyVO2Max") or {}
        d, val = _parse_date_dict(vo2.get("date")), _opt_float(vo2.get("vo2Max"))
        if d and val is not None:
            raw_lvl = vo2.get("cardioFitnessLevel")
            level = (
                str(raw_lvl).replace("_", " ").title()
                if raw_lvl and raw_lvl != "CARDIO_FITNESS_LEVEL_UNSPECIFIED"
                else None
            )
            vo2_num = round(val, 1)
            vo2_entries.append((d, vo2_num, level))
            if d in days_map:
                days_map[d].vo2_max = vo2_num

    weight_samples: list[tuple[datetime, float]] = []
    weight_by_day: dict[date, list[float]] = {}
    for p in res.get("weight", []):
        w = p.get("weight") or {}
        grams, dt = (
            _opt_float(w.get("weightGrams")),
            _parse_sample_local_dt(w.get("sampleTime"), tz),
        )
        if grams and grams > 0 and dt:
            kg = grams / 1000.0
            weight_samples.append((dt, kg))
            weight_by_day.setdefault(dt.date(), []).append(kg)
    for d, vals in weight_by_day.items():
        if d in days_map:
            days_map[d].weight_kg = round(sum(vals) / len(vals), 2)

    bf_samples: list[tuple[datetime, float]] = []
    bf_by_day: dict[date, list[float]] = {}
    for p in res.get("body_fat", []):
        bf = p.get("bodyFat") or {}
        pct, dt = _opt_float(bf.get("percentage")), _parse_sample_local_dt(bf.get("sampleTime"), tz)
        if pct and 0 < pct <= 100 and dt:
            bf_samples.append((dt, pct))
            bf_by_day.setdefault(dt.date(), []).append(pct)
    for d, vals in bf_by_day.items():
        if d in days_map:
            days_map[d].body_fat_pct = round(sum(vals) / len(vals), 1)

    height_samples: list[tuple[datetime, float]] = []
    for p in res.get("height", []):
        h = p.get("height") or {}
        mm, dt = (
            _opt_float(h.get("heightMillimeters")),
            _parse_sample_local_dt(h.get("sampleTime"), tz),
        )
        if mm and mm > 0:
            height_samples.append((dt or datetime.min.replace(tzinfo=tz), mm / 10.0))

    latest_weight_kg = latest_weight_date = weight_7d_avg_kg = weight_30d_delta_kg = None
    if weight_samples:
        latest_dt, latest_kg = max(weight_samples, key=lambda x: x[0])
        latest_weight_kg, latest_weight_date = round(latest_kg, 1), latest_dt.date().isoformat()
        daily_avgs = {d: sum(v) / len(v) for d, v in sorted(weight_by_day.items())}
        recent_7d = [
            v for d, v in daily_avgs.items() if end_date - timedelta(days=6) <= d <= end_date
        ]
        if recent_7d:
            weight_7d_avg_kg = round(sum(recent_7d) / len(recent_7d), 1)
        if len(daily_avgs) >= 2:
            dates = sorted(daily_avgs)
            weight_30d_delta_kg = round(daily_avgs[dates[-1]] - daily_avgs[dates[0]], 2)

    latest_bf = latest_bf_date = None
    if bf_samples:
        bf_dt, bf_pct = max(bf_samples, key=lambda x: x[0])
        latest_bf, latest_bf_date = round(bf_pct, 1), bf_dt.date().isoformat()

    height_cm = round(max(height_samples, key=lambda x: x[0])[1], 1) if height_samples else None
    bmi = (
        round(latest_weight_kg / ((height_cm / 100.0) ** 2), 1)
        if latest_weight_kg and height_cm
        else None
    )

    latest_vo2 = latest_vo2_date = latest_level = None
    if vo2_entries:
        vo2_d, latest_vo2, latest_level = max(vo2_entries, key=lambda x: x[0])
        latest_vo2_date = vo2_d.isoformat()

    snap = BodyMetricsSnapshot(
        latest_weight_kg=latest_weight_kg,
        latest_weight_date=latest_weight_date,
        weight_7d_avg_kg=weight_7d_avg_kg,
        weight_30d_delta_kg=weight_30d_delta_kg,
        latest_body_fat_pct=latest_bf,
        latest_body_fat_date=latest_bf_date,
        height_cm=height_cm,
        bmi=bmi,
        latest_vo2_max=latest_vo2,
        latest_vo2_max_date=latest_vo2_date,
        latest_cardio_fitness_level=latest_level,
    )
    return (
        snap
        if any(getattr(snap, f) is not None for f in BodyMetricsSnapshot.model_fields)
        else None
    )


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
    tasks: dict[str, Awaitable[list[dict[str, Any]]]] = {
        "nutrition": _safe_daily_rollup(
            client,
            "nutrition-log",
            start_local,
            end_local,
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        ),
        "hydration": _safe_daily_rollup(
            client,
            "hydration-log",
            start_local,
            end_local,
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        ),
        "steps": _safe_daily_rollup(
            client,
            "steps",
            start_local,
            end_local,
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        ),
        "active_energy": _safe_daily_rollup(
            client,
            "active-energy-burned",
            start_local,
            end_local,
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        ),
        "total_calories": _safe_daily_rollup(
            client,
            "total-calories",
            start_local,
            end_local,
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        ),
        "azm": _safe_daily_rollup(
            client,
            "active-zone-minutes",
            start_local,
            end_local,
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        ),
        "sedentary": _safe_daily_rollup(
            client,
            "sedentary-period",
            start_local,
            end_local,
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        ),
        "sleep": _safe_reconcile(
            client,
            "sleep",
            _range_filter("sleep.interval.civil_end_time", start_str, end_str),
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        ),
        "exercise": _safe_reconcile(
            client,
            "exercise",
            _range_filter("exercise.interval.civil_start_time", start_str, end_str),
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        ),
        "rhr": _safe_reconcile(
            client,
            "daily-resting-heart-rate",
            _range_filter("daily_resting_heart_rate.date", start_str, end_str),
            page_size=100,
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        ),
        "hrv": _safe_reconcile(
            client,
            "daily-heart-rate-variability",
            _range_filter("daily_heart_rate_variability.date", start_str, end_str),
            page_size=100,
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        ),
        "vo2": _safe_reconcile(
            client,
            "daily-vo2-max",
            _range_filter("daily_vo2_max.date", lookback_str, end_str),
            page_size=100,
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        ),
    }
    if include_meal_details:
        tasks["meal_details"] = _safe_reconcile(
            client,
            "nutrition-log",
            _range_filter("nutrition_log.interval.civil_start_time", start_str, end_str),
            page_size=100,
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        )
    if include_body_lookback:
        tasks["weight"] = _safe_reconcile(
            client,
            "weight",
            _range_filter("weight.sample_time.civil_time", lookback_str, end_str),
            page_size=100,
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        )
        tasks["body_fat"] = _safe_reconcile(
            client,
            "body-fat",
            _range_filter("body_fat.sample_time.civil_time", lookback_str, end_str),
            page_size=100,
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        )
        tasks["height"] = _safe_reconcile(
            client,
            "height",
            filter_expr=None,
            page_size=1000,
            error_tracker=error_tracker,
            skipped_403=skipped_403,
        )

    res = await _gather_cancelling_on_auth_error(tasks)
    attempted = len(tasks) - len(skipped_403)
    if attempted > 0 and len(error_tracker) == attempted:
        raise next(iter(error_tracker.values()))
    days_map = {
        start_date + timedelta(days=i): DailyHealthSummary(day=start_date + timedelta(days=i))
        for i in range((end_date - start_date).days + 1)
    }

    for p in res["nutrition"]:
        if (d := _civil_date_from_rollup(p)) in days_map:
            _apply_nutrition_rollup(days_map[d], p.get("nutritionLog") or {})
    for p in res["hydration"]:
        if (d := _civil_date_from_rollup(p)) in days_map:
            _apply_hydration_rollup(days_map[d], p.get("hydrationLog") or {})
    for p in res["steps"]:
        if (d := _civil_date_from_rollup(p)) in days_map:
            days_map[d].steps = int((p.get("steps") or {}).get("countSum") or 0)
    for p in res["active_energy"]:
        if (d := _civil_date_from_rollup(p)) in days_map:
            days_map[d].active_calories_kcal = float(
                (p.get("activeEnergyBurned") or {}).get("kcalSum") or 0.0
            )
    for p in res["total_calories"]:
        if (d := _civil_date_from_rollup(p)) in days_map:
            _apply_total_calories_rollup(days_map[d], p.get("totalCalories") or {})
    for p in res["azm"]:
        if (d := _civil_date_from_rollup(p)) in days_map:
            azm = p.get("activeZoneMinutes") or {}
            fb, cd, pk = (
                int(azm.get("sumInFatBurnHeartZone") or 0),
                int(azm.get("sumInCardioHeartZone") or 0),
                int(azm.get("sumInPeakHeartZone") or 0),
            )
            days_map[d].azm_fat_burn, days_map[d].azm_cardio, days_map[d].azm_peak = fb, cd, pk
            days_map[d].active_zone_minutes = fb + cd + pk
    for p in res["sedentary"]:
        if (d := _civil_date_from_rollup(p)) in days_map:
            sec = parse_protobuf_duration_seconds(
                (p.get("sedentaryPeriod") or {}).get("durationSum")
            )
            if sec and sec > 0:
                days_map[d].sedentary_minutes = int(round(sec / 60.0))

    for p in res["sleep"]:
        if (parsed := _parse_sleep_point(p, tz)) and (
            d := date.fromisoformat(parsed.date_label)
        ) in days_map:
            days_map[d].sleep_sessions.append(parsed)
    for p in res["exercise"]:
        if (parsed_ex := _parse_exercise_point(p, tz)) and (
            d := date.fromisoformat(parsed_ex.date_label)
        ) in days_map:
            days_map[d].exercises.append(parsed_ex)
    for p in res.get("meal_details", []):
        if (parsed_meal := _parse_meal_log_point(p, tz)) and parsed_meal[0] in days_map:
            days_map[parsed_meal[0]].meals.append(parsed_meal[1])

    body_snapshot = _apply_body_and_recovery(days_map, end_date, tz, res)
    for day_summary in days_map.values():
        if day_summary.meals:
            day_summary.meals.sort(key=lambda m: m.time_label)
        _compute_calorie_balance(day_summary)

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
    points: list[dict[str, Any]],
    *,
    target_date: date,
    tz: ZoneInfo,
    max_chars: int = 1800,
) -> str:
    """Compact 7 days of Google Health nutrition-log points into ~300-500 tokens.

    Intent:
        Give meal analysis visibility into weekly eating patterns (including
        meals logged directly in Fitbit / Google Health outside the bot) while
        staying safely within BYOK free-tier TPM limits.

    Constraints:
        - Days ``-6`` to ``-2``: 1 compact daily summary line per day.
        - Yesterday and Today: meals grouped by date and meal bucket.
        - Hard-capped at ``max_chars``.
    """
    if not points:
        return ""

    by_day: dict[date, list[MealLogSummary]] = {}
    start_day = target_date - timedelta(days=6)
    for point in points:
        parsed = _parse_meal_log_point(point, tz)
        if parsed is None:
            continue
        day_d, meal = parsed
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


async def get_meal_context_bundle(
    client: ScopedGoogleHealthProtocol,
    *,
    target_date: date,
    tz: ZoneInfo,
    include_7d_history: bool = False,
) -> tuple[DailyHealthSummary | None, str | None]:
    """Fetch today's lightweight meal context and optional compacted 7-day nutrition history.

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

    nutrition_pts = results["nutrition"]
    hydration_pts = results["hydration"]
    total_cal_pts = results["total_calories"]
    exercise_pts = results["exercise"]
    history_pts = results.get("history", [])

    summary = DailyHealthSummary(day=target_date)
    for p in nutrition_pts:
        if _civil_date_from_rollup(p) == target_date:
            _apply_nutrition_rollup(summary, p.get("nutritionLog") or {})
    for p in hydration_pts:
        if _civil_date_from_rollup(p) == target_date:
            _apply_hydration_rollup(summary, p.get("hydrationLog") or {})
    for p in total_cal_pts:
        if _civil_date_from_rollup(p) == target_date:
            _apply_total_calories_rollup(summary, p.get("totalCalories") or {})
    for p in exercise_pts:
        if (parsed_ex := _parse_exercise_point(p, tz)) and parsed_ex.date_label == start_str:
            summary.exercises.append(parsed_ex)

    _compute_calorie_balance(summary)
    compact_7d = (
        compact_7d_nutrition_history(history_pts, target_date=target_date, tz=tz) or None
        if include_7d_history
        else None
    )
    return summary, compact_7d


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
