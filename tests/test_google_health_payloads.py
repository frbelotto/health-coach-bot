from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx2
import pytest

from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.google_health.models import (
    MealType,
    build_hydration_log_payload,
    build_nutrition_log_payload,
)
from app.google_health.queries import (
    get_daily_summary,
    get_health_range_summary,
    get_today_meal_context,
)
from app.oauth_server import GOOGLE_HEALTH_SCOPES


def test_build_nutrition_log_payload_formats_offsets_and_nutrients_in_grams() -> None:
    tz = ZoneInfo("America/Sao_Paulo")
    consumed_at = datetime(2026, 12, 3, 12, 30, tzinfo=tz)

    payload = build_nutrition_log_payload(
        food_display_name="Prato Feito",
        meal_type=MealType.LUNCH,
        consumed_at=consumed_at,
        tz=tz,
        calories_kcal=650.0,
        carbs_grams=72.5,
        fat_grams=18.2,
        protein_grams=42.0,
        fiber_grams=9.5,
        sodium_mg=850.0,
    )

    nl = payload["nutritionLog"]
    assert nl["foodDisplayName"] == "Prato Feito"
    assert nl["mealType"] == "LUNCH"
    assert nl["interval"]["startUtcOffset"] == "-10800s"
    assert nl["interval"]["endUtcOffset"] == "-10800s"
    assert nl["energy"] == {"kcal": 650.0}
    assert nl["totalCarbohydrate"] == {"grams": 72.5}
    assert nl["totalFat"] == {"grams": 18.2}

    nutrients = {n["nutrient"]: n["quantity"]["grams"] for n in nl["nutrients"]}
    assert nutrients["PROTEIN"] == 42.0
    assert nutrients["DIETARY_FIBER"] == 9.5
    assert nutrients["SODIUM"] == pytest.approx(0.85)


def test_build_hydration_log_payload() -> None:
    tz = ZoneInfo("America/Sao_Paulo")
    consumed_at = datetime(2026, 12, 3, 15, 0, tzinfo=tz)
    payload = build_hydration_log_payload(milliliters=500, consumed_at=consumed_at, tz=tz)

    hl = payload["hydrationLog"]
    assert hl["amountConsumed"] == {"milliliters": 500.0, "userProvidedUnit": "MILLILITER"}
    assert hl["interval"]["startUtcOffset"] == "-10800s"


@pytest.mark.asyncio
async def test_client_create_delete_and_range_summary(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    await db.init()
    await db.save_oauth_tokens(
        access_token="valid-token",
        refresh_token="refresh-123",
        expires_in_seconds=3600,
        scope="test-scope",
    )

    calls: list[tuple[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/nutrition-log/dataPoints") and request.method == "POST":
            return httpx2.Response(
                200,
                json={"done": True, "response": {"name": "users/me/dataTypes/nutrition-log/dataPoints/dp-1"}},
            )
        if request.url.path.endswith("/nutrition-log/dataPoints:batchDelete"):
            return httpx2.Response(200, json={"done": True, "response": {}})
        if request.url.path.endswith("/nutrition-log/dataPoints:dailyRollUp"):
            return httpx2.Response(
                200,
                json={
                    "rollupDataPoints": [
                        {
                            "civilStartTime": {"date": {"year": 2026, "month": 12, "day": 3}},
                            "nutritionLog": {
                                "energy": {"kcalSum": 1850},
                                "totalCarbohydrate": {"gramsSum": 200},
                                "totalFat": {"gramsSum": 60},
                                "nutrients": [{"nutrient": "PROTEIN", "quantity": {"gramsSum": 130}}],
                            },
                        }
                    ]
                },
            )
        if request.url.path.endswith("/hydration-log/dataPoints:dailyRollUp"):
            return httpx2.Response(
                200,
                json={
                    "rollupDataPoints": [
                        {
                            "civilStartTime": {"date": {"year": 2026, "month": 12, "day": 3}},
                            "hydrationLog": {"amountConsumed": {"millilitersSum": 2200}},
                        }
                    ]
                },
            )
        if request.url.path.endswith("/steps/dataPoints:dailyRollUp"):
            return httpx2.Response(
                200,
                json={
                    "rollupDataPoints": [
                        {
                            "civilStartTime": {"date": {"year": 2026, "month": 12, "day": 3}},
                            "steps": {"countSum": "8500"},
                        }
                    ]
                },
            )
        if request.url.path.endswith("/active-energy-burned/dataPoints:dailyRollUp"):
            return httpx2.Response(200, json={"rollupDataPoints": []})
        if request.url.path.endswith("/sleep/dataPoints:reconcile"):
            return httpx2.Response(
                200,
                json={
                    "dataPoints": [
                        {
                            "sleep": {
                                "interval": {
                                    "startTime": "2026-12-03T02:00:00Z",
                                    "endTime": "2026-12-03T10:00:00Z",
                                },
                                "summary": {"minutesAsleep": "440", "minutesInSleepPeriod": "480"},
                                "metadata": {"mainSleep": True},
                            }
                        }
                    ]
                },
            )
        if request.url.path.endswith("/exercise/dataPoints:reconcile"):
            return httpx2.Response(
                200,
                json={
                    "dataPoints": [
                        {
                            "exercise": {
                                "interval": {
                                    "startTime": "2026-12-03T12:00:00Z",
                                    "endTime": "2026-12-03T12:45:00Z",
                                },
                                "exerciseType": "STRENGTH_TRAINING",
                                "displayName": "Upper Body Hypertrophy",
                            }
                        }
                    ]
                },
            )
        return httpx2.Response(404, json={"error": "not mocked"})

    transport = httpx2.MockTransport(handler)
    async with httpx2.AsyncClient(transport=transport) as http_client:
        settings = Settings(_env_file=None, database_path=tmp_path / "test.db")
        gh = GoogleHealthClient(settings, db, http_client=http_client)

        created_name = await gh.create_nutrition_log({"nutritionLog": {}})
        assert created_name == "users/me/dataTypes/nutrition-log/dataPoints/dp-1"

        await gh.batch_delete("nutrition-log", [created_name])

        summary = await get_health_range_summary(
            gh,
            start_date=date(2026, 12, 3),
            end_date=date(2026, 12, 3),
            tz=ZoneInfo("America/Sao_Paulo"),
        )
        day = summary.days[0]
        assert day.calories_consumed_kcal == 1850
        assert day.protein_grams == 130
        assert day.hydration_ml == 2200
        assert day.steps == 8500
        assert day.sleep_sessions[0].total_minutes_asleep == 440
        assert day.exercises[0].duration_minutes == 45
        assert day.exercises[0].exercise_type == "Strength Training"
        assert day.exercises[0].display_name == "Upper Body Hypertrophy"

    assert ("POST", "/v4/users/me/dataTypes/nutrition-log/dataPoints:batchDelete") in calls


def test_oauth_scopes_only_nutrition_write_and_five_scopes() -> None:
    """Verify exactly 5 scopes exist and only nutrition.writeonly requests write permission."""
    assert len(GOOGLE_HEALTH_SCOPES) == 5
    assert (
        "https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly"
        in GOOGLE_HEALTH_SCOPES
    )
    write_scopes = [scope for scope in GOOGLE_HEALTH_SCOPES if "write" in scope]
    assert write_scopes == ["https://www.googleapis.com/auth/googlehealth.nutrition.writeonly"]


@pytest.mark.asyncio
async def test_client_pagination_for_daily_rollup_and_reconcile(tmp_path: Path) -> None:
    """Verify daily_rollup nextPageToken loop and reconcile optional filter + exercise 25-cap."""
    db = Database(tmp_path / "test.db")
    await db.init()
    await db.save_oauth_tokens(
        access_token="valid-access",
        refresh_token="refresh-tok",
        expires_in_seconds=3600,
        scope="all",
    )

    rollup_bodies: list[dict[str, object]] = []
    reconcile_params: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/total-calories/dataPoints:dailyRollUp"):
            body = json.loads(request.content.decode("utf-8"))
            rollup_bodies.append(body)
            if "pageToken" not in body:
                return httpx2.Response(
                    200,
                    json={
                        "rollupDataPoints": [{"totalCalories": {"kcalSum": 2100}}],
                        "nextPageToken": "p2",
                    },
                )
            return httpx2.Response(
                200,
                json={"rollupDataPoints": [{"totalCalories": {"kcalSum": 2250}}]},
            )
        if request.url.path.endswith("/exercise/dataPoints:reconcile"):
            params = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
            reconcile_params.append(params)
            if "pageToken" not in params:
                return httpx2.Response(
                    200,
                    json={"dataPoints": [{"exercise": {"id": 1}}], "nextPageToken": "e2"},
                )
            return httpx2.Response(200, json={"dataPoints": [{"exercise": {"id": 2}}]})
        return httpx2.Response(404, json={"error": "not mocked"})

    tz = ZoneInfo("America/Sao_Paulo")
    transport = httpx2.MockTransport(handler)
    async with httpx2.AsyncClient(transport=transport) as http_client:
        settings = Settings(_env_file=None, database_path=tmp_path / "test.db")
        gh = GoogleHealthClient(settings, db, http_client=http_client)

        rollups = await gh.daily_rollup(
            "total-calories",
            start_local=datetime(2026, 11, 1, 0, 0, tzinfo=tz),
            end_local=datetime(2026, 11, 20, 0, 0, tzinfo=tz),
            page_size=14,
        )
        assert len(rollups) == 2
        assert rollup_bodies[0]["pageSize"] == 14
        assert "pageToken" not in rollup_bodies[0]
        assert rollup_bodies[1]["pageToken"] == "p2"

        exercises = await gh.reconcile("exercise", filter_expr=None, page_size=100)
        assert len(exercises) == 2
        assert reconcile_params[0]["pageSize"] == "25"
        assert "filter" not in reconcile_params[0]
        assert reconcile_params[1]["pageToken"] == "e2"


@pytest.mark.asyncio
async def test_full_v4_daily_and_range_aggregation_and_body_snapshot(tmp_path: Path) -> None:
    """Verify parsing of all Google Health v4 metrics, durations, int64 strings, and BodyMetricsSnapshot."""
    db = Database(tmp_path / "test.db")
    await db.init()
    await db.save_oauth_tokens(
        access_token="valid-access",
        refresh_token="refresh-tok",
        expires_in_seconds=3600,
        scope="all",
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        dec3_civil = {"date": {"year": 2026, "month": 12, "day": 3}}
        if path.endswith("/nutrition-log/dataPoints:dailyRollUp"):
            return httpx2.Response(
                200,
                json={
                    "rollupDataPoints": [
                        {
                            "civilStartTime": dec3_civil,
                            "nutritionLog": {
                                "energy": {"kcalSum": 1900},
                                "totalCarbohydrate": {"gramsSum": 180},
                                "totalFat": {"gramsSum": 60},
                                "nutrients": [
                                    {"nutrient": "PROTEIN", "quantity": {"gramsSum": 140}},
                                    {"nutrient": "DIETARY_FIBER", "quantity": {"gramsSum": 28}},
                                    {"nutrient": "SUGAR", "quantity": {"gramsSum": 35}},
                                    {"nutrient": "SATURATED_FAT", "quantity": {"gramsSum": 14}},
                                    {"nutrient": "SODIUM", "quantity": {"gramsSum": 1.95}},
                                ],
                            },
                        }
                    ]
                },
            )
        if path.endswith("/hydration-log/dataPoints:dailyRollUp"):
            return httpx2.Response(
                200,
                json={
                    "rollupDataPoints": [
                        {"civilStartTime": dec3_civil, "hydrationLog": {"amountConsumed": {"millilitersSum": 2500}}}
                    ]
                },
            )
        if path.endswith("/steps/dataPoints:dailyRollUp"):
            return httpx2.Response(
                200,
                json={"rollupDataPoints": [{"civilStartTime": dec3_civil, "steps": {"countSum": "9200"}}]},
            )
        if path.endswith("/active-energy-burned/dataPoints:dailyRollUp"):
            return httpx2.Response(
                200,
                json={
                    "rollupDataPoints": [
                        {"civilStartTime": dec3_civil, "activeEnergyBurned": {"kcalSum": 540.0}}
                    ]
                },
            )
        if path.endswith("/total-calories/dataPoints:dailyRollUp"):
            return httpx2.Response(
                200,
                json={"rollupDataPoints": [{"civilStartTime": dec3_civil, "totalCalories": {"kcalSum": 2450.0}}]},
            )
        if path.endswith("/active-zone-minutes/dataPoints:dailyRollUp"):
            return httpx2.Response(
                200,
                json={
                    "rollupDataPoints": [
                        {
                            "civilStartTime": dec3_civil,
                            "activeZoneMinutes": {
                                "sumInFatBurnHeartZone": "25",
                                "sumInCardioHeartZone": "18",
                                "sumInPeakHeartZone": "4",
                            },
                        }
                    ]
                },
            )
        if path.endswith("/sedentary-period/dataPoints:dailyRollUp"):
            return httpx2.Response(
                200,
                json={
                    "rollupDataPoints": [
                        {"civilStartTime": dec3_civil, "sedentaryPeriod": {"durationSum": "21600s"}}
                    ]
                },
            )
        if path.endswith("/sleep/dataPoints:reconcile"):
            return httpx2.Response(
                200,
                json={
                    "dataPoints": [
                        {
                            "sleep": {
                                "interval": {
                                    "startTime": "2026-12-03T02:00:00Z",
                                    "endTime": "2026-12-03T10:00:00Z",
                                },
                                "summary": {
                                    "minutesAsleep": "420",
                                    "minutesInSleepPeriod": "480",
                                    "stagesSummary": [
                                        {"type": "DEEP", "minutes": "90"},
                                        {"type": "REM", "minutes": "100"},
                                    ],
                                },
                            }
                        }
                    ]
                },
            )
        if path.endswith("/exercise/dataPoints:reconcile"):
            return httpx2.Response(
                200,
                json={
                    "dataPoints": [
                        {
                            "exercise": {
                                "interval": {
                                    "startTime": "2026-12-03T15:00:00Z",
                                    "endTime": "2026-12-03T16:00:00Z",
                                },
                                "exerciseType": "SOCCER",
                                "displayName": "Futebol Quinta",
                                "activeDuration": "2400s",
                                "metricsSummary": {
                                    "caloriesKcal": 480.0,
                                    "distanceMillimeters": 5250000,
                                    "averageHeartRateBeatsPerMinute": "152",
                                    "activeZoneMinutes": "42",
                                },
                                "notes": "Jogo intenso",
                            }
                        }
                    ]
                },
            )
        if path.endswith("/nutrition-log/dataPoints:reconcile"):
            return httpx2.Response(
                200,
                json={
                    "dataPoints": [
                        {
                            "nutritionLog": {
                                "interval": {"startTime": "2026-12-03T15:30:00Z"},
                                "mealType": "LUNCH",
                                "foodDisplayName": "Prato Executivo",
                                "energy": {"kcal": 720},
                                "totalCarbohydrate": {"grams": 65},
                                "totalFat": {"grams": 20},
                                "nutrients": [
                                    {"nutrient": "PROTEIN", "quantity": {"grams": 52}},
                                    {"nutrient": "SUGAR", "quantity": {"grams": 4}},
                                    {"nutrient": "SATURATED_FAT", "quantity": {"grams": 6}},
                                    {"nutrient": "SODIUM", "quantity": {"grams": 0.9}},
                                ],
                            }
                        }
                    ]
                },
            )
        if path.endswith("/daily-resting-heart-rate/dataPoints:reconcile"):
            return httpx2.Response(
                200,
                json={"dataPoints": [{"dailyRestingHeartRate": {"date": dec3_civil["date"], "beatsPerMinute": "58"}}]},
            )
        if path.endswith("/daily-heart-rate-variability/dataPoints:reconcile"):
            return httpx2.Response(
                200,
                json={
                    "dataPoints": [
                        {
                            "dailyHeartRateVariability": {
                                "date": dec3_civil["date"],
                                "averageHeartRateVariabilityMilliseconds": 46.4,
                            }
                        }
                    ]
                },
            )
        if path.endswith("/daily-vo2-max/dataPoints:reconcile"):
            return httpx2.Response(
                200,
                json={
                    "dataPoints": [
                        {
                            "dailyVo2Max": {
                                "date": {"year": 2026, "month": 12, "day": 2},
                                "vo2Max": 44.2,
                                "cardioFitnessLevel": "GOOD",
                            }
                        }
                    ]
                },
            )
        if path.endswith("/weight/dataPoints:reconcile"):
            return httpx2.Response(
                200,
                json={
                    "dataPoints": [
                        {
                            "weight": {
                                "weightGrams": 82000,
                                "sampleTime": {"physicalTime": "2026-11-15T11:00:00Z"},
                            }
                        },
                        {
                            "weight": {
                                "weightGrams": 80000,
                                "sampleTime": {"physicalTime": "2026-12-03T11:00:00Z"},
                            }
                        },
                    ]
                },
            )
        if path.endswith("/body-fat/dataPoints:reconcile"):
            return httpx2.Response(
                200,
                json={
                    "dataPoints": [
                        {
                            "bodyFat": {
                                "percentage": 19.4,
                                "sampleTime": {"physicalTime": "2026-12-03T11:00:00Z"},
                            }
                        }
                    ]
                },
            )
        if path.endswith("/height/dataPoints:reconcile"):
            return httpx2.Response(
                200,
                json={
                    "dataPoints": [
                        {
                            "height": {
                                "heightMillimeters": "1800",
                                "sampleTime": {"physicalTime": "2026-11-01T11:00:00Z"},
                            }
                        }
                    ]
                },
            )
        return httpx2.Response(404, json={"error": "not mocked"})

    tz = ZoneInfo("America/Sao_Paulo")
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        settings = Settings(_env_file=None, database_path=tmp_path / "test.db")
        gh = GoogleHealthClient(settings, db, http_client=http_client)

        daily = await get_daily_summary(gh, target_date=date(2026, 12, 3), tz=tz)
        assert daily.calories_consumed_kcal == 1900.0
        assert daily.sugar_grams == 35.0
        assert daily.saturated_fat_grams == 14.0
        assert daily.sodium_mg == 1950.0
        assert daily.total_calories_kcal == 2450.0
        assert daily.active_calories_kcal == 540.0
        assert daily.calorie_balance_kcal == pytest.approx(-550.0)
        assert daily.steps == 9200
        assert daily.active_zone_minutes == 47
        assert daily.azm_fat_burn == 25
        assert daily.azm_cardio == 18
        assert daily.azm_peak == 4
        assert daily.sedentary_minutes == 360

        assert daily.sleep_sessions[0].bedtime_local == "23:00"
        assert daily.sleep_sessions[0].wake_time_local == "07:00"
        assert daily.sleep_sessions[0].efficiency_pct == 88

        ex = daily.exercises[0]
        assert ex.duration_minutes == 60
        assert ex.active_duration_minutes == 40
        assert ex.calories_kcal == 480.0
        assert ex.distance_km == 5.25
        assert ex.avg_heart_rate_bpm == 152
        assert ex.active_zone_minutes == 42
        assert ex.notes == "Jogo intenso"

        assert len(daily.meals) == 1
        assert daily.meals[0].time_label == "12:30"
        assert daily.meals[0].food_name == "Prato Executivo"
        assert daily.meals[0].sodium_mg == 900.0

        assert daily.resting_heart_rate_bpm == 58
        assert daily.hrv_ms == 46.4
        assert daily.weight_kg == 80.0
        assert daily.body_fat_pct == 19.4
        assert daily.body_snapshot is not None
        assert daily.body_snapshot.latest_weight_kg == 80.0
        assert daily.body_snapshot.weight_7d_avg_kg == 80.0
        assert daily.body_snapshot.weight_30d_delta_kg == -2.0
        assert daily.body_snapshot.height_cm == 180.0
        assert daily.body_snapshot.bmi == 24.7
        assert daily.body_snapshot.latest_vo2_max == 44.2
        assert daily.body_snapshot.latest_cardio_fitness_level == "Good"

        weekly = await get_health_range_summary(
            gh,
            start_date=date(2026, 12, 2),
            end_date=date(2026, 12, 3),
            tz=tz,
        )
        assert weekly.avg_total_calories_kcal == 2450.0
        assert weekly.avg_calorie_balance_kcal == pytest.approx(-550.0)
        assert weekly.avg_resting_heart_rate_bpm == 58.0
        assert weekly.avg_hrv_ms == 46.4
        assert weekly.avg_active_zone_minutes == 23
        assert weekly.avg_sedentary_minutes == 180


@pytest.mark.asyncio
async def test_graceful_403_degradation_and_lightweight_meal_context(tmp_path: Path) -> None:
    """Verify HTTP 403 on optional scope degrades cleanly and get_today_meal_context issues only 4 calls."""
    db = Database(tmp_path / "test.db")
    await db.init()
    await db.save_oauth_tokens(
        access_token="valid-access",
        refresh_token="refresh-tok",
        expires_in_seconds=3600,
        scope="core",
    )

    called_paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        called_paths.append(path)
        dec3_civil = {"date": {"year": 2026, "month": 12, "day": 3}}
        if path.endswith("/nutrition-log/dataPoints:dailyRollUp"):
            return httpx2.Response(
                200,
                json={"rollupDataPoints": [{"civilStartTime": dec3_civil, "nutritionLog": {"energy": {"kcalSum": 1500}}}]},
            )
        if path.endswith("/hydration-log/dataPoints:dailyRollUp"):
            return httpx2.Response(
                200,
                json={
                    "rollupDataPoints": [
                        {"civilStartTime": dec3_civil, "hydrationLog": {"amountConsumed": {"millilitersSum": 1800}}}
                    ]
                },
            )
        if path.endswith("/total-calories/dataPoints:dailyRollUp"):
            return httpx2.Response(
                200,
                json={"rollupDataPoints": [{"civilStartTime": dec3_civil, "totalCalories": {"kcalSum": 2200}}]},
            )
        if path.endswith(
            (
                "/weight/dataPoints:reconcile",
                "/body-fat/dataPoints:reconcile",
                "/height/dataPoints:reconcile",
                "/daily-resting-heart-rate/dataPoints:reconcile",
                "/daily-heart-rate-variability/dataPoints:reconcile",
                "/daily-vo2-max/dataPoints:reconcile",
            )
        ):
            return httpx2.Response(403, json={"error": "insufficient_scope"})
        return httpx2.Response(200, json={})

    tz = ZoneInfo("America/Sao_Paulo")
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        settings = Settings(_env_file=None, database_path=tmp_path / "test.db")
        gh = GoogleHealthClient(settings, db, http_client=http_client)

        daily = await get_daily_summary(gh, target_date=date(2026, 12, 3), tz=tz)
        assert daily.calories_consumed_kcal == 1500.0
        assert daily.calorie_balance_kcal == pytest.approx(-700.0)
        assert daily.body_snapshot is None
        assert daily.resting_heart_rate_bpm is None
        assert daily.hrv_ms is None
        assert daily.vo2_max is None

        called_paths.clear()
        meal_ctx = await get_today_meal_context(gh, target_date=date(2026, 12, 3), tz=tz)
        assert meal_ctx is not None
        assert meal_ctx.calories_consumed_kcal == 1500.0
        assert meal_ctx.hydration_ml == 1800.0
        assert meal_ctx.total_calories_kcal == 2200.0
        assert meal_ctx.calorie_balance_kcal == pytest.approx(-700.0)
        assert set(called_paths) == {
            "/v4/users/me/dataTypes/nutrition-log/dataPoints:dailyRollUp",
            "/v4/users/me/dataTypes/hydration-log/dataPoints:dailyRollUp",
            "/v4/users/me/dataTypes/total-calories/dataPoints:dailyRollUp",
            "/v4/users/me/dataTypes/exercise/dataPoints:reconcile",
        }
        assert len(called_paths) == 4

    # Unauthenticated client returns None without raising
    unauth_db = Database(tmp_path / "unauth.db")
    await unauth_db.init()
    unauth_gh = GoogleHealthClient(Settings(_env_file=None, database_path=tmp_path / "unauth.db"), unauth_db)
    try:
        assert await get_today_meal_context(unauth_gh, target_date=date(2026, 12, 3), tz=tz) is None
    finally:
        await unauth_gh.close()
