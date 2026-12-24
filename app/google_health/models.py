from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field


class MealType(StrEnum):
    MEAL_TYPE_UNSPECIFIED = "MEAL_TYPE_UNSPECIFIED"
    BREAKFAST = "BREAKFAST"
    LUNCH = "LUNCH"
    DINNER = "DINNER"
    SNACK = "SNACK"


class NutrientEnum(StrEnum):
    PROTEIN = "PROTEIN"
    DIETARY_FIBER = "DIETARY_FIBER"
    SUGAR = "SUGAR"
    SODIUM = "SODIUM"
    SATURATED_FAT = "SATURATED_FAT"
    CHOLESTEROL = "CHOLESTEROL"
    POTASSIUM = "POTASSIUM"
    CALCIUM = "CALCIUM"
    IRON = "IRON"


def format_utc_offset(dt: datetime) -> str:
    """Format UTC offset as a protobuf Duration string expected by the API (e.g., '-10800s')."""
    offset = dt.utcoffset()
    seconds = int(offset.total_seconds()) if offset else 0
    return f"{seconds}s"


def build_session_interval(
    consumed_at: datetime,
    tz: ZoneInfo,
    duration_minutes: int = 20,
) -> dict[str, str]:
    """Build SessionTimeInterval with DST-safe UTC arithmetic and offsets."""
    local_start = (
        consumed_at.astimezone(tz) if consumed_at.tzinfo else consumed_at.replace(tzinfo=tz)
    )
    start_utc = local_start.astimezone(UTC)
    end_utc = start_utc + timedelta(minutes=max(duration_minutes, 1))
    local_end = end_utc.astimezone(tz)
    return {
        "startTime": start_utc.isoformat().replace("+00:00", "Z"),
        "startUtcOffset": format_utc_offset(local_start),
        "endTime": end_utc.isoformat().replace("+00:00", "Z"),
        "endUtcOffset": format_utc_offset(local_end),
    }


def build_civil_datetime(dt: datetime) -> dict[str, Any]:
    return {
        "date": {"year": dt.year, "month": dt.month, "day": dt.day},
        "time": {
            "hours": dt.hour,
            "minutes": dt.minute,
            "seconds": dt.second,
            "nanos": 0,
        },
    }


def build_nutrition_log_payload(
    *,
    food_display_name: str,
    meal_type: MealType,
    consumed_at: datetime,
    tz: ZoneInfo,
    calories_kcal: float,
    carbs_grams: float,
    fat_grams: float,
    protein_grams: float = 0.0,
    fiber_grams: float = 0.0,
    sugar_grams: float = 0.0,
    sodium_mg: float = 0.0,
    saturated_fat_grams: float = 0.0,
) -> dict[str, Any]:
    """Build the official NutritionLog (anonymous food) payload for POST /nutrition-log/dataPoints."""
    nutrients: list[dict[str, Any]] = []
    if protein_grams > 0:
        nutrients.append(
            {"nutrient": NutrientEnum.PROTEIN.value, "quantity": {"grams": round(protein_grams, 2)}}
        )
    if fiber_grams > 0:
        nutrients.append(
            {
                "nutrient": NutrientEnum.DIETARY_FIBER.value,
                "quantity": {"grams": round(fiber_grams, 2)},
            }
        )
    if sugar_grams > 0:
        nutrients.append(
            {"nutrient": NutrientEnum.SUGAR.value, "quantity": {"grams": round(sugar_grams, 2)}}
        )
    if saturated_fat_grams > 0:
        nutrients.append(
            {
                "nutrient": NutrientEnum.SATURATED_FAT.value,
                "quantity": {"grams": round(saturated_fat_grams, 2)},
            }
        )
    if sodium_mg > 0:
        # API v4 always requires grams in the nutrients[] array
        nutrients.append(
            {
                "nutrient": NutrientEnum.SODIUM.value,
                "quantity": {"grams": round(sodium_mg / 1000.0, 4)},
            }
        )

    nutrition_log: dict[str, Any] = {
        "interval": build_session_interval(consumed_at, tz, duration_minutes=20),
        "foodDisplayName": food_display_name[:120],
        "mealType": meal_type.value,
        "energy": {"kcal": round(max(calories_kcal, 0.0), 1)},
        "totalCarbohydrate": {"grams": round(max(carbs_grams, 0.0), 2)},
        "totalFat": {"grams": round(max(fat_grams, 0.0), 2)},
    }
    if nutrients:
        nutrition_log["nutrients"] = nutrients

    return {"nutritionLog": nutrition_log}


def build_hydration_log_payload(
    *,
    milliliters: float,
    consumed_at: datetime,
    tz: ZoneInfo,
) -> dict[str, Any]:
    """Build the official HydrationLog payload for POST /hydration-log/dataPoints."""
    return {
        "hydrationLog": {
            "interval": build_session_interval(consumed_at, tz, duration_minutes=1),
            "amountConsumed": {
                "milliliters": round(max(milliliters, 1.0), 1),
                "userProvidedUnit": "MILLILITER",
            },
        }
    }


def parse_protobuf_duration_seconds(value: str | None) -> float | None:
    """Parse a protobuf Duration string (e.g. '1800s', '3600.5s') into seconds."""
    if not value or not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned.endswith("s"):
        return None
    try:
        return float(cleaned[:-1])
    except ValueError:
        return None


class MealLogSummary(BaseModel):
    time_label: str
    meal_type: str
    food_name: str
    calories_kcal: float = 0.0
    protein_grams: float = 0.0
    carbs_grams: float = 0.0
    fat_grams: float = 0.0
    fiber_grams: float = 0.0
    sugar_grams: float = 0.0
    sodium_mg: float = 0.0
    saturated_fat_grams: float = 0.0


class SleepSummary(BaseModel):
    date_label: str
    total_minutes_asleep: int = 0
    minutes_in_bed: int = 0
    deep_minutes: int = 0
    rem_minutes: int = 0
    light_minutes: int = 0
    awake_minutes: int = 0
    main_sleep: bool = True
    bedtime_local: str | None = None
    wake_time_local: str | None = None
    efficiency_pct: int | None = None


class ExerciseSummary(BaseModel):
    date_label: str
    exercise_type: str
    display_name: str | None = None
    duration_minutes: int
    calories_kcal: float | None = None
    active_duration_minutes: int | None = None
    distance_km: float | None = None
    avg_heart_rate_bpm: int | None = None
    active_zone_minutes: int | None = None
    notes: str | None = None


class BodyMetricsSnapshot(BaseModel):
    latest_weight_kg: float | None = None
    latest_weight_date: str | None = None
    weight_7d_avg_kg: float | None = None
    weight_30d_delta_kg: float | None = None
    latest_body_fat_pct: float | None = None
    latest_body_fat_date: str | None = None
    height_cm: float | None = None
    bmi: float | None = None
    latest_vo2_max: float | None = None
    latest_vo2_max_date: str | None = None
    latest_cardio_fitness_level: str | None = None


class DailyHealthSummary(BaseModel):
    day: date
    calories_consumed_kcal: float = 0.0
    carbs_grams: float = 0.0
    fat_grams: float = 0.0
    protein_grams: float = 0.0
    fiber_grams: float = 0.0
    sugar_grams: float = 0.0
    sodium_mg: float = 0.0
    saturated_fat_grams: float = 0.0
    meals: list[MealLogSummary] = Field(default_factory=list)
    hydration_ml: float = 0.0
    steps: int = 0
    active_calories_kcal: float = 0.0
    total_calories_kcal: float = 0.0
    calorie_balance_kcal: float | None = None
    active_zone_minutes: int = 0
    azm_fat_burn: int = 0
    azm_cardio: int = 0
    azm_peak: int = 0
    sedentary_minutes: int = 0
    sleep_sessions: list[SleepSummary] = Field(default_factory=list)
    exercises: list[ExerciseSummary] = Field(default_factory=list)
    weight_kg: float | None = None
    body_fat_pct: float | None = None
    resting_heart_rate_bpm: int | None = None
    hrv_ms: float | None = None
    vo2_max: float | None = None
    body_snapshot: BodyMetricsSnapshot | None = None


class WeeklyHealthSummary(BaseModel):
    start_date: date
    end_date: date
    days: list[DailyHealthSummary] = Field(default_factory=list)
    avg_calories_kcal: float = 0.0
    avg_protein_grams: float = 0.0
    avg_hydration_ml: float = 0.0
    avg_steps: int = 0
    avg_sleep_minutes: int = 0
    total_exercises: int = 0
    total_exercise_minutes: int = 0
    avg_total_calories_kcal: float = 0.0
    avg_calorie_balance_kcal: float | None = None
    avg_active_zone_minutes: int = 0
    avg_sedentary_minutes: int = 0
    avg_resting_heart_rate_bpm: float | None = None
    avg_hrv_ms: float | None = None
    body_snapshot: BodyMetricsSnapshot | None = None
