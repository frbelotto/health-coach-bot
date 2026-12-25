"""Parsers and rollup reducers for Google Health API v4 data points."""

from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.google_health.models import (
    BodyMetricsSnapshot,
    DailyHealthSummary,
    ExerciseSummary,
    MealLogSummary,
    SleepSummary,
    parse_protobuf_duration_seconds,
)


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


def _parse_date_dict(raw: dict[str, Any] | None) -> date | None:
    if not raw or not isinstance(raw, dict):
        return None
    try:
        return date(int(raw["year"]), int(raw["month"]), int(raw["day"]))
    except KeyError, TypeError, ValueError:
        return None


def civil_date_from_rollup(point: dict[str, Any]) -> date | None:
    """Extract the civil start date from a Google Health dailyRollUp point."""
    return _parse_date_dict((point.get("civilStartTime") or {}).get("date"))


_NUTRIENT_FIELD_MAP: frozendict[str, str] = frozendict(
    {
        "PROTEIN": "protein",
        "DIETARY_FIBER": "fiber",
        "SUGAR": "sugar",
        "SATURATED_FAT": "saturated_fat",
    }
)


def parse_iso_dt(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp (including trailing ``Z``), returning None on failure."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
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
    physical = parse_iso_dt(sample_time.get("physicalTime"))
    return physical.astimezone(tz) if physical else None


def _extract_nutrients(nutrients: list[dict[str, Any]] | None, qty_key: str) -> dict[str, float]:
    out = {"protein": 0.0, "fiber": 0.0, "sugar": 0.0, "saturated_fat": 0.0, "sodium_mg": 0.0}
    for nut in nutrients or []:
        name = nut.get("nutrient")
        grams = float((nut.get("quantity") or {}).get(qty_key) or 0.0)
        if name in _NUTRIENT_FIELD_MAP:
            out[_NUTRIENT_FIELD_MAP[name]] = grams
        elif name == "SODIUM":
            out["sodium_mg"] = round(grams * 1000.0, 1)
    return out


def apply_nutrition_rollup(day: DailyHealthSummary, n: dict[str, Any]) -> None:
    """Populate nutrition fields on ``day`` from a ``nutritionLog`` rollup payload."""
    nut = _extract_nutrients(n.get("nutrients"), "gramsSum")
    day.calories_consumed_kcal = float((n.get("energy") or {}).get("kcalSum") or 0.0)
    day.carbs_grams = float((n.get("totalCarbohydrate") or {}).get("gramsSum") or 0.0)
    day.fat_grams = float((n.get("totalFat") or {}).get("gramsSum") or 0.0)
    day.protein_grams = nut["protein"]
    day.fiber_grams = nut["fiber"]
    day.sugar_grams = nut["sugar"]
    day.saturated_fat_grams = nut["saturated_fat"]
    day.sodium_mg = nut["sodium_mg"]


def apply_hydration_rollup(day: DailyHealthSummary, h: dict[str, Any]) -> None:
    """Populate hydration milliliters on ``day`` from a ``hydrationLog`` rollup payload."""
    day.hydration_ml = float((h.get("amountConsumed") or {}).get("millilitersSum") or 0.0)


def apply_total_calories_rollup(day: DailyHealthSummary, tc: dict[str, Any]) -> None:
    """Populate total calories burned on ``day`` from a ``totalCalories`` rollup payload."""
    day.total_calories_kcal = round(float(tc.get("kcalSum") or 0.0), 1)


def compute_calorie_balance(day: DailyHealthSummary) -> None:
    """Compute net calorie balance when both intake and expenditure are positive."""
    if day.total_calories_kcal > 0 and day.calories_consumed_kcal > 0:
        day.calorie_balance_kcal = round(day.calories_consumed_kcal - day.total_calories_kcal, 1)


def parse_sleep_point(point: dict[str, Any], tz: ZoneInfo) -> SleepSummary | None:
    """Parse a Google Health ``sleep`` data point into a ``SleepSummary``."""
    sleep = point.get("sleep") or {}
    interval = sleep.get("interval") or {}
    end_dt = parse_iso_dt(interval.get("endTime"))
    start_dt = parse_iso_dt(interval.get("startTime"))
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


def parse_exercise_point(point: dict[str, Any], tz: ZoneInfo) -> ExerciseSummary | None:
    """Parse a Google Health ``exercise`` data point into an ``ExerciseSummary``."""
    exercise = point.get("exercise") or {}
    interval = exercise.get("interval") or {}
    start_dt, end_dt = (
        parse_iso_dt(interval.get("startTime")),
        parse_iso_dt(interval.get("endTime")),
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
        active_duration_minutes=max(round(active_sec / 60.0), 1)
        if active_sec and active_sec > 0
        else None,
        distance_km=round(dist_mm / 1_000_000.0, 2) if dist_mm and dist_mm > 0 else None,
        avg_heart_rate_bpm=_opt_int(metrics.get("averageHeartRateBeatsPerMinute")),
        active_zone_minutes=_opt_int(metrics.get("activeZoneMinutes")),
        notes=str(raw_notes).strip() or None if raw_notes else None,
    )


def parse_meal_log_point(point: dict[str, Any], tz: ZoneInfo) -> tuple[date, MealLogSummary] | None:
    """Parse a Google Health ``nutritionLog`` point into ``(local_date, MealLogSummary)``."""
    nl = point.get("nutritionLog") or {}
    interval = nl.get("interval") or {}
    local_start = _parse_civil_datetime_dict(interval.get("civilStartTime"), tz)
    if local_start is None:
        start_dt = parse_iso_dt(interval.get("startTime"))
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


def apply_body_and_recovery(
    days_map: dict[date, DailyHealthSummary],
    end_date: date,
    tz: ZoneInfo,
    res: dict[str, list[dict[str, Any]]],
) -> BodyMetricsSnapshot | None:
    """Apply RHR, HRV, VO2 max, weight, body fat, and height series onto ``days_map``."""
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
