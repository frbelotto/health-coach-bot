from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.google_health.client import GoogleHealthAPIError, GoogleHealthAuthError, GoogleHealthClient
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


def _parse_date_dict(raw: dict[str, Any] | None) -> date | None:
    if not raw or not isinstance(raw, dict):
        return None
    try:
        return date(int(raw["year"]), int(raw["month"]), int(raw["day"]))
    except (KeyError, TypeError, ValueError):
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
    try:
        hour = int(t.get("hours") or 0)
        minute = int(t.get("minutes") or 0)
        second = int(t.get("seconds") or 0)
        return datetime.combine(d, time(hour=hour, minute=minute, second=second), tzinfo=tz)
    except (TypeError, ValueError):
        return datetime.combine(d, time.min, tzinfo=tz)


def _parse_sample_local_dt(sample_time: dict[str, Any] | None, tz: ZoneInfo) -> datetime | None:
    if not sample_time or not isinstance(sample_time, dict):
        return None
    physical = _parse_iso_dt(sample_time.get("physicalTime"))
    if physical:
        return physical.astimezone(tz)
    return _parse_civil_datetime_dict(sample_time.get("civilTime"), tz)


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
    bedtime_local = start_dt.astimezone(tz).strftime("%H:%M") if start_dt else None
    wake_time_local = local_end.strftime("%H:%M")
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
        main_sleep=main_sleep,
        bedtime_local=bedtime_local,
        wake_time_local=wake_time_local,
        efficiency_pct=efficiency_pct,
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

    active_sec = parse_protobuf_duration_seconds(exercise.get("activeDuration"))
    active_duration_minutes = (
        max(int(round(active_sec / 60.0)), 1) if active_sec is not None and active_sec > 0 else None
    )

    metrics = exercise.get("metricsSummary") or {}
    calories: float | None = None
    if metrics.get("caloriesKcal") is not None:
        calories = float(metrics["caloriesKcal"])
    elif isinstance(metrics.get("calories"), dict) and "kcal" in metrics["calories"]:
        calories = float(metrics["calories"]["kcal"])

    distance_km: float | None = None
    if metrics.get("distanceMillimeters") is not None:
        dist_val = float(metrics["distanceMillimeters"])
        if dist_val > 0:
            distance_km = round(dist_val / 1_000_000.0, 2)

    avg_heart_rate_bpm: int | None = None
    if metrics.get("averageHeartRateBeatsPerMinute") is not None:
        try:
            avg_heart_rate_bpm = int(metrics["averageHeartRateBeatsPerMinute"])
        except (TypeError, ValueError):
            avg_heart_rate_bpm = None

    active_zone_minutes: int | None = None
    if metrics.get("activeZoneMinutes") is not None:
        try:
            active_zone_minutes = int(metrics["activeZoneMinutes"])
        except (TypeError, ValueError):
            active_zone_minutes = None

    raw_notes = exercise.get("notes")
    notes = str(raw_notes).strip() or None if raw_notes else None

    return ExerciseSummary(
        date_label=local_start.date().isoformat(),
        exercise_type=ex_type,
        display_name=display_name,
        duration_minutes=duration_min,
        calories_kcal=calories,
        active_duration_minutes=active_duration_minutes,
        distance_km=distance_km,
        avg_heart_rate_bpm=avg_heart_rate_bpm,
        active_zone_minutes=active_zone_minutes,
        notes=notes,
    )


def _parse_meal_log_point(point: dict[str, Any], tz: ZoneInfo) -> tuple[date, MealLogSummary] | None:
    nl = point.get("nutritionLog") or {}
    interval = nl.get("interval") or {}
    start_dt = _parse_iso_dt(interval.get("startTime"))
    if start_dt:
        local_start = start_dt.astimezone(tz)
    else:
        local_start = _parse_civil_datetime_dict(interval.get("civilStartTime"), tz)
    if not local_start:
        return None

    protein = 0.0
    fiber = 0.0
    sugar = 0.0
    saturated_fat = 0.0
    sodium_mg = 0.0
    for nut in nl.get("nutrients") or []:
        nut_name = nut.get("nutrient")
        grams = float((nut.get("quantity") or {}).get("grams") or 0.0)
        if nut_name == "PROTEIN":
            protein = grams
        elif nut_name == "DIETARY_FIBER":
            fiber = grams
        elif nut_name == "SUGAR":
            sugar = grams
        elif nut_name == "SATURATED_FAT":
            saturated_fat = grams
        elif nut_name == "SODIUM":
            sodium_mg = round(grams * 1000.0, 1)

    return (
        local_start.date(),
        MealLogSummary(
            time_label=local_start.strftime("%H:%M"),
            meal_type=str(nl.get("mealType") or "MEAL_TYPE_UNSPECIFIED"),
            food_name=str(nl.get("foodDisplayName") or "Meal"),
            calories_kcal=round(float((nl.get("energy") or {}).get("kcal") or 0.0), 1),
            protein_grams=round(protein, 1),
            carbs_grams=round(float((nl.get("totalCarbohydrate") or {}).get("grams") or 0.0), 1),
            fat_grams=round(float((nl.get("totalFat") or {}).get("grams") or 0.0), 1),
            fiber_grams=round(fiber, 1),
            sugar_grams=round(sugar, 1),
            sodium_mg=sodium_mg,
            saturated_fat_grams=round(saturated_fat, 1),
        ),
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
        if exc.status_code == 403:
            logger.info("Google Health scope not granted for %s; skipping gracefully.", data_type)
        else:
            logger.warning("Failed to query dailyRollUp (%s): %s", data_type, exc)
        return []


async def _safe_reconcile(
    client: GoogleHealthClient,
    data_type: str,
    filter_expr: str | None = None,
    *,
    page_size: int = 25,
) -> list[dict[str, Any]]:
    try:
        return await client.reconcile(data_type, filter_expr=filter_expr, page_size=page_size)
    except GoogleHealthAPIError as exc:
        if exc.status_code == 403:
            logger.info("Google Health scope not granted for %s; skipping gracefully.", data_type)
        else:
            logger.warning("Failed to query reconcile (%s): %s", data_type, exc)
        return []


async def get_health_range_summary(
    client: GoogleHealthClient,
    *,
    start_date: date,
    end_date: date,
    tz: ZoneInfo,
    include_meal_details: bool = False,
    include_body_lookback: bool = True,
) -> WeeklyHealthSummary:
    """Aggregate nutrition, hydration, activity, energy, sleep, exercise, body, and recovery metrics."""
    start_local = datetime.combine(start_date, time.min, tzinfo=tz)
    end_exclusive_date = end_date + timedelta(days=1)
    end_local = datetime.combine(end_exclusive_date, time.min, tzinfo=tz)

    start_str = start_date.isoformat()
    end_str = end_exclusive_date.isoformat()
    lookback_start = min(start_date, end_date - timedelta(days=29))
    lookback_start_str = lookback_start.isoformat()

    async def _empty_list() -> list[dict[str, Any]]:
        return []

    nutrition_task = _safe_daily_rollup(client, "nutrition-log", start_local, end_local)
    hydration_task = _safe_daily_rollup(client, "hydration-log", start_local, end_local)
    steps_task = _safe_daily_rollup(client, "steps", start_local, end_local)
    active_energy_task = _safe_daily_rollup(client, "active-energy-burned", start_local, end_local)
    total_calories_task = _safe_daily_rollup(client, "total-calories", start_local, end_local)
    azm_task = _safe_daily_rollup(client, "active-zone-minutes", start_local, end_local)
    sedentary_task = _safe_daily_rollup(client, "sedentary-period", start_local, end_local)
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
    rhr_task = _safe_reconcile(
        client,
        "daily-resting-heart-rate",
        f'daily_resting_heart_rate.date >= "{start_str}" AND daily_resting_heart_rate.date < "{end_str}"',
        page_size=100,
    )
    hrv_task = _safe_reconcile(
        client,
        "daily-heart-rate-variability",
        f'daily_heart_rate_variability.date >= "{start_str}" AND daily_heart_rate_variability.date < "{end_str}"',
        page_size=100,
    )
    vo2_task = _safe_reconcile(
        client,
        "daily-vo2-max",
        f'daily_vo2_max.date >= "{lookback_start_str}" AND daily_vo2_max.date < "{end_str}"',
        page_size=100,
    )
    meal_details_task = (
        _safe_reconcile(
            client,
            "nutrition-log",
            f'nutrition_log.interval.civil_start_time >= "{start_str}" AND nutrition_log.interval.civil_start_time < "{end_str}"',
            page_size=100,
        )
        if include_meal_details
        else _empty_list()
    )
    weight_task = (
        _safe_reconcile(
            client,
            "weight",
            f'weight.sample_time.civil_time >= "{lookback_start_str}" AND weight.sample_time.civil_time < "{end_str}"',
            page_size=100,
        )
        if include_body_lookback
        else _empty_list()
    )
    body_fat_task = (
        _safe_reconcile(
            client,
            "body-fat",
            f'body_fat.sample_time.civil_time >= "{lookback_start_str}" AND body_fat.sample_time.civil_time < "{end_str}"',
            page_size=100,
        )
        if include_body_lookback
        else _empty_list()
    )
    height_task = (
        _safe_reconcile(client, "height", filter_expr=None, page_size=25)
        if include_body_lookback
        else _empty_list()
    )

    (
        nutrition_points,
        hydration_points,
        steps_points,
        active_points,
        total_calories_points,
        azm_points,
        sedentary_points,
        sleep_points,
        exercise_points,
        rhr_points,
        hrv_points,
        vo2_points,
        meal_detail_points,
        weight_points,
        body_fat_points,
        height_points,
    ) = await asyncio.gather(
        nutrition_task,
        hydration_task,
        steps_task,
        active_energy_task,
        total_calories_task,
        azm_task,
        sedentary_task,
        sleep_task,
        exercise_task,
        rhr_task,
        hrv_task,
        vo2_task,
        meal_details_task,
        weight_task,
        body_fat_task,
        height_task,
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
                elif nut_name == "SUGAR":
                    days_map[d].sugar_grams = grams
                elif nut_name == "SATURATED_FAT":
                    days_map[d].saturated_fat_grams = grams
                elif nut_name == "SODIUM":
                    days_map[d].sodium_mg = round(grams * 1000.0, 1)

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

    for p in total_calories_points:
        d = _civil_date_from_rollup(p)
        if d and d in days_map:
            tc = p.get("totalCalories") or {}
            days_map[d].total_calories_kcal = round(float(tc.get("kcalSum") or 0.0), 1)

    for p in azm_points:
        d = _civil_date_from_rollup(p)
        if d and d in days_map:
            azm = p.get("activeZoneMinutes") or {}
            fat_burn = int(azm.get("sumInFatBurnHeartZone") or 0)
            cardio = int(azm.get("sumInCardioHeartZone") or 0)
            peak = int(azm.get("sumInPeakHeartZone") or 0)
            days_map[d].azm_fat_burn = fat_burn
            days_map[d].azm_cardio = cardio
            days_map[d].azm_peak = peak
            days_map[d].active_zone_minutes = fat_burn + cardio + peak

    for p in sedentary_points:
        d = _civil_date_from_rollup(p)
        if d and d in days_map:
            sp = p.get("sedentaryPeriod") or {}
            sec = parse_protobuf_duration_seconds(sp.get("durationSum"))
            if sec is not None and sec > 0:
                days_map[d].sedentary_minutes = int(round(sec / 60.0))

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

    for p in meal_detail_points:
        parsed_meal = _parse_meal_log_point(p, tz)
        if parsed_meal:
            meal_date, meal_summary = parsed_meal
            if meal_date in days_map:
                days_map[meal_date].meals.append(meal_summary)

    for day_summary in days_map.values():
        if day_summary.meals:
            day_summary.meals.sort(key=lambda m: m.time_label)

    for p in rhr_points:
        rhr = p.get("dailyRestingHeartRate") or {}
        d = _parse_date_dict(rhr.get("date"))
        if d and d in days_map and rhr.get("beatsPerMinute") is not None:
            try:
                days_map[d].resting_heart_rate_bpm = int(rhr["beatsPerMinute"])
            except (TypeError, ValueError):
                pass

    for p in hrv_points:
        hrv = p.get("dailyHeartRateVariability") or {}
        d = _parse_date_dict(hrv.get("date"))
        val = hrv.get("averageHeartRateVariabilityMilliseconds")
        if d and d in days_map and val is not None:
            days_map[d].hrv_ms = round(float(val), 1)

    vo2_entries: list[tuple[date, float, str | None]] = []
    for p in vo2_points:
        vo2 = p.get("dailyVo2Max") or p.get("dailyVO2Max") or {}
        d = _parse_date_dict(vo2.get("date"))
        val = vo2.get("vo2Max")
        if d and val is not None:
            level_raw = vo2.get("cardioFitnessLevel")
            level = (
                str(level_raw).replace("_", " ").title()
                if level_raw and level_raw != "CARDIO_FITNESS_LEVEL_UNSPECIFIED"
                else None
            )
            vo2_num = round(float(val), 1)
            vo2_entries.append((d, vo2_num, level))
            if d in days_map:
                days_map[d].vo2_max = vo2_num

    # Weight lookback & per-day averages
    weight_samples: list[tuple[datetime, float]] = []
    weight_by_day: dict[date, list[float]] = {}
    for p in weight_points:
        w = p.get("weight") or {}
        grams = w.get("weightGrams")
        dt = _parse_sample_local_dt(w.get("sampleTime"), tz)
        if grams is not None and dt is not None:
            kg = float(grams) / 1000.0
            if kg > 0:
                weight_samples.append((dt, kg))
                weight_by_day.setdefault(dt.date(), []).append(kg)

    for d, vals in weight_by_day.items():
        if d in days_map:
            days_map[d].weight_kg = round(sum(vals) / len(vals), 2)

    # Body fat lookback & per-day averages
    bf_samples: list[tuple[datetime, float]] = []
    bf_by_day: dict[date, list[float]] = {}
    for p in body_fat_points:
        bf = p.get("bodyFat") or {}
        pct = bf.get("percentage")
        dt = _parse_sample_local_dt(bf.get("sampleTime"), tz)
        if pct is not None and dt is not None:
            pct_val = float(pct)
            if 0 < pct_val <= 100:
                bf_samples.append((dt, pct_val))
                bf_by_day.setdefault(dt.date(), []).append(pct_val)

    for d, vals in bf_by_day.items():
        if d in days_map:
            days_map[d].body_fat_pct = round(sum(vals) / len(vals), 1)

    # Height (latest measurement)
    height_samples: list[tuple[datetime, float]] = []
    for p in height_points:
        h = p.get("height") or {}
        mm = h.get("heightMillimeters")
        dt = _parse_sample_local_dt(h.get("sampleTime"), tz)
        if mm is not None:
            try:
                cm = float(mm) / 10.0
            except (TypeError, ValueError):
                cm = 0.0
            if cm > 0:
                height_samples.append((dt or datetime.min.replace(tzinfo=tz), cm))

    # Build BodyMetricsSnapshot
    latest_weight_kg: float | None = None
    latest_weight_date: str | None = None
    weight_7d_avg_kg: float | None = None
    weight_30d_delta_kg: float | None = None
    if weight_samples:
        weight_samples.sort(key=lambda item: item[0], reverse=True)
        latest_dt, latest_kg = weight_samples[0]
        latest_weight_kg = round(latest_kg, 1)
        latest_weight_date = latest_dt.date().isoformat()

        daily_weight_avgs = {
            d: sum(vals) / len(vals) for d, vals in sorted(weight_by_day.items())
        }
        seven_days_ago = end_date - timedelta(days=6)
        recent_7d = [val for d, val in daily_weight_avgs.items() if seven_days_ago <= d <= end_date]
        if recent_7d:
            weight_7d_avg_kg = round(sum(recent_7d) / len(recent_7d), 1)
        if len(daily_weight_avgs) >= 2:
            ordered_dates = sorted(daily_weight_avgs.keys())
            weight_30d_delta_kg = round(
                daily_weight_avgs[ordered_dates[-1]] - daily_weight_avgs[ordered_dates[0]],
                2,
            )

    latest_body_fat_pct: float | None = None
    latest_body_fat_date: str | None = None
    if bf_samples:
        bf_samples.sort(key=lambda item: item[0], reverse=True)
        bf_dt, bf_pct = bf_samples[0]
        latest_body_fat_pct = round(bf_pct, 1)
        latest_body_fat_date = bf_dt.date().isoformat()

    height_cm: float | None = None
    if height_samples:
        height_samples.sort(key=lambda item: item[0], reverse=True)
        height_cm = round(height_samples[0][1], 1)

    bmi: float | None = None
    if latest_weight_kg is not None and height_cm is not None and height_cm > 0:
        bmi = round(latest_weight_kg / ((height_cm / 100.0) ** 2), 1)

    latest_vo2_max: float | None = None
    latest_vo2_max_date: str | None = None
    latest_cardio_fitness_level: str | None = None
    if vo2_entries:
        vo2_entries.sort(key=lambda item: item[0], reverse=True)
        vo2_d, vo2_val, vo2_level = vo2_entries[0]
        latest_vo2_max = vo2_val
        latest_vo2_max_date = vo2_d.isoformat()
        latest_cardio_fitness_level = vo2_level

    snapshot_candidate = BodyMetricsSnapshot(
        latest_weight_kg=latest_weight_kg,
        latest_weight_date=latest_weight_date,
        weight_7d_avg_kg=weight_7d_avg_kg,
        weight_30d_delta_kg=weight_30d_delta_kg,
        latest_body_fat_pct=latest_body_fat_pct,
        latest_body_fat_date=latest_body_fat_date,
        height_cm=height_cm,
        bmi=bmi,
        latest_vo2_max=latest_vo2_max,
        latest_vo2_max_date=latest_vo2_max_date,
        latest_cardio_fitness_level=latest_cardio_fitness_level,
    )
    body_snapshot = (
        snapshot_candidate
        if any(
            getattr(snapshot_candidate, field) is not None
            for field in BodyMetricsSnapshot.model_fields
        )
        else None
    )

    for day_summary in days_map.values():
        if day_summary.total_calories_kcal > 0 and day_summary.calories_consumed_kcal > 0:
            day_summary.calorie_balance_kcal = round(
                day_summary.calories_consumed_kcal - day_summary.total_calories_kcal,
                1,
            )

    ordered_days = [days_map[k] for k in sorted(days_map.keys())]
    n_days = max(len(ordered_days), 1)

    nutrition_days = [d for d in ordered_days if d.calories_consumed_kcal > 0]
    total_cal_days = [d for d in ordered_days if d.total_calories_kcal > 0]
    balance_days = [d for d in ordered_days if d.calorie_balance_kcal is not None]
    rhr_days = [d.resting_heart_rate_bpm for d in ordered_days if d.resting_heart_rate_bpm is not None]
    hrv_days = [d.hrv_ms for d in ordered_days if d.hrv_ms is not None]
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
        avg_total_calories_kcal=(
            round(sum(d.total_calories_kcal for d in total_cal_days) / len(total_cal_days), 1)
            if total_cal_days
            else 0.0
        ),
        avg_calorie_balance_kcal=(
            round(sum(d.calorie_balance_kcal for d in balance_days if d.calorie_balance_kcal is not None) / len(balance_days), 1)
            if balance_days
            else None
        ),
        avg_active_zone_minutes=int(sum(d.active_zone_minutes for d in ordered_days) / n_days),
        avg_sedentary_minutes=int(sum(d.sedentary_minutes for d in ordered_days) / n_days),
        avg_resting_heart_rate_bpm=(
            round(sum(rhr_days) / len(rhr_days), 1) if rhr_days else None
        ),
        avg_hrv_ms=(round(sum(hrv_days) / len(hrv_days), 1) if hrv_days else None),
        body_snapshot=body_snapshot,
    )


async def get_daily_summary(
    client: GoogleHealthClient,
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


async def get_today_meal_context(
    client: GoogleHealthClient,
    *,
    target_date: date,
    tz: ZoneInfo,
) -> DailyHealthSummary | None:
    """Lightweight 4-call context fetch (nutrition, hydration, total calories, workouts) that never fails."""
    start_local = datetime.combine(target_date, time.min, tzinfo=tz)
    end_exclusive_date = target_date + timedelta(days=1)
    end_local = datetime.combine(end_exclusive_date, time.min, tzinfo=tz)
    start_str = target_date.isoformat()
    end_str = end_exclusive_date.isoformat()

    try:
        nutrition_points, hydration_points, total_cal_points, exercise_points = await asyncio.gather(
            _safe_daily_rollup(client, "nutrition-log", start_local, end_local),
            _safe_daily_rollup(client, "hydration-log", start_local, end_local),
            _safe_daily_rollup(client, "total-calories", start_local, end_local),
            _safe_reconcile(
                client,
                "exercise",
                f'exercise.interval.civil_start_time >= "{start_str}" AND exercise.interval.civil_start_time < "{end_str}"',
            ),
        )
    except (GoogleHealthAuthError, GoogleHealthAPIError) as exc:
        logger.info("Skipping Google Health meal context fetch: %s", exc)
        return None
    except Exception as exc:
        logger.warning("Unexpected error fetching Google Health meal context: %s", exc)
        return None

    summary = DailyHealthSummary(day=target_date)
    for p in nutrition_points:
        if _civil_date_from_rollup(p) == target_date:
            n = p.get("nutritionLog") or {}
            summary.calories_consumed_kcal = float((n.get("energy") or {}).get("kcalSum") or 0.0)
            summary.carbs_grams = float((n.get("totalCarbohydrate") or {}).get("gramsSum") or 0.0)
            summary.fat_grams = float((n.get("totalFat") or {}).get("gramsSum") or 0.0)
            for nut in n.get("nutrients") or []:
                nut_name = nut.get("nutrient")
                grams = float((nut.get("quantity") or {}).get("gramsSum") or 0.0)
                if nut_name == "PROTEIN":
                    summary.protein_grams = grams
                elif nut_name == "DIETARY_FIBER":
                    summary.fiber_grams = grams
                elif nut_name == "SUGAR":
                    summary.sugar_grams = grams
                elif nut_name == "SATURATED_FAT":
                    summary.saturated_fat_grams = grams
                elif nut_name == "SODIUM":
                    summary.sodium_mg = round(grams * 1000.0, 1)

    for p in hydration_points:
        if _civil_date_from_rollup(p) == target_date:
            h = p.get("hydrationLog") or {}
            summary.hydration_ml = float((h.get("amountConsumed") or {}).get("millilitersSum") or 0.0)

    for p in total_cal_points:
        if _civil_date_from_rollup(p) == target_date:
            tc = p.get("totalCalories") or {}
            summary.total_calories_kcal = round(float(tc.get("kcalSum") or 0.0), 1)

    for p in exercise_points:
        parsed_ex = _parse_exercise_point(p, tz)
        if parsed_ex and parsed_ex.date_label == start_str:
            summary.exercises.append(parsed_ex)

    if summary.total_calories_kcal > 0 and summary.calories_consumed_kcal > 0:
        summary.calorie_balance_kcal = round(
            summary.calories_consumed_kcal - summary.total_calories_kcal,
            1,
        )

    return summary
