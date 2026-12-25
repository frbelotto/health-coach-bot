from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx2
import pytest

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
from tests.conftest import TEST_FERNET_KEY, make_connected_gh_db, make_test_settings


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


def _make_core_summary_routes() -> dict[str, dict[str, object]]:
    return {
        "/nutrition-log/dataPoints": {
            "done": True,
            "response": {"name": "users/me/dataTypes/nutrition-log/dataPoints/dp-1"},
        },
        "/nutrition-log/dataPoints:batchDelete": {"done": True, "response": {}},
        "/nutrition-log/dataPoints:dailyRollUp": {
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
        "/hydration-log/dataPoints:dailyRollUp": {
            "rollupDataPoints": [
                {
                    "civilStartTime": {"date": {"year": 2026, "month": 12, "day": 3}},
                    "hydrationLog": {"amountConsumed": {"millilitersSum": 2200}},
                }
            ]
        },
        "/steps/dataPoints:dailyRollUp": {
            "rollupDataPoints": [
                {
                    "civilStartTime": {"date": {"year": 2026, "month": 12, "day": 3}},
                    "steps": {"countSum": "8500"},
                }
            ]
        },
        "/active-energy-burned/dataPoints:dailyRollUp": {"rollupDataPoints": []},
        "/sleep/dataPoints:reconcile": {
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
        "/exercise/dataPoints:reconcile": {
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
    }


def _make_route_handler(
    routes: dict[str, dict[str, object]],
    *,
    calls: list[tuple[str, str]] | None = None,
    forbidden_suffixes: tuple[str, ...] = (),
):
    def handler(request: httpx2.Request) -> httpx2.Response:
        if calls is not None:
            calls.append((request.method, request.url.path))
        for suffix, payload in routes.items():
            if request.url.path.endswith(suffix):
                return httpx2.Response(200, json=payload)
        if forbidden_suffixes and request.url.path.endswith(forbidden_suffixes):
            return httpx2.Response(403, json={"error": "insufficient_scope"})
        return httpx2.Response(404, json={"error": "not mocked"})

    return handler


@pytest.mark.asyncio
async def test_client_create_and_batch_delete_nutrition_log(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    routes = _make_core_summary_routes()
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(_make_route_handler(routes, calls=calls))
    ) as http_client:
        _settings, _db, gh_client = await make_connected_gh_db(
            tmp_path,
            http_client=http_client,
            access_token="valid-token",
            refresh_token="refresh-123",
            expires_in_seconds=3600,
            scope="test-scope",
        )
        gh = gh_client.for_user(777)
        created_name = await gh.create_nutrition_log({"nutritionLog": {}})
        assert created_name == "users/me/dataTypes/nutrition-log/dataPoints/dp-1"
        await gh.batch_delete("nutrition-log", [created_name])

    assert ("POST", "/v4/users/me/dataTypes/nutrition-log/dataPoints:batchDelete") in calls


@pytest.mark.asyncio
async def test_range_summary_maps_core_metrics_and_sessions(tmp_path: Path) -> None:
    routes = _make_core_summary_routes()
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(_make_route_handler(routes))
    ) as http_client:
        _settings, _db, gh_client = await make_connected_gh_db(
            tmp_path,
            http_client=http_client,
            access_token="valid-token",
            refresh_token="refresh-123",
            expires_in_seconds=3600,
            scope="test-scope",
        )
        summary = await get_health_range_summary(
            gh_client.for_user(777),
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


def test_oauth_scopes_only_nutrition_write_and_five_scopes() -> None:
    """Verify exactly 5 scopes exist and only nutrition.writeonly requests write permission."""
    assert len(GOOGLE_HEALTH_SCOPES) == 5
    assert (
        "https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly"
        in GOOGLE_HEALTH_SCOPES
    )
    assert [s for s in GOOGLE_HEALTH_SCOPES if "write" in s] == [
        "https://www.googleapis.com/auth/googlehealth.nutrition.writeonly"
    ]


@pytest.mark.asyncio
async def test_client_pagination_for_daily_rollup_and_reconcile(tmp_path: Path) -> None:
    """Verify daily_rollup nextPageToken loop and reconcile optional filter + exercise 25-cap."""
    db = Database(tmp_path / "test.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(777)
    await db.save_oauth_tokens(
        777,
        access_token="valid-access",
        refresh_token="refresh-tok",
        expires_in_seconds=3600,
        scope="all",
    )

    rollup_bodies, reconcile_params = [], []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/total-calories/dataPoints:dailyRollUp"):
            body = json.loads(request.content.decode("utf-8"))
            rollup_bodies.append(body)
            return httpx2.Response(
                200,
                json={
                    "rollupDataPoints": [{"totalCalories": {"kcalSum": 2250}}]
                    if "pageToken" in body
                    else [{"totalCalories": {"kcalSum": 2100}}],
                    **({} if "pageToken" in body else {"nextPageToken": "p2"}),
                },
            )
        if request.url.path.endswith("/exercise/dataPoints:reconcile"):
            params = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
            reconcile_params.append(params)
            return httpx2.Response(
                200,
                json={
                    "dataPoints": [{"exercise": {"id": 2}}]
                    if "pageToken" in params
                    else [{"exercise": {"id": 1}}],
                    **({} if "pageToken" in params else {"nextPageToken": "e2"}),
                },
            )
        return httpx2.Response(404, json={"error": "not mocked"})

    tz = ZoneInfo("America/Sao_Paulo")
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        gh = GoogleHealthClient(
            make_test_settings(tmp_path, database_path=tmp_path / "test.db"),
            db,
            http_client=http_client,
        ).for_user(777)
        rollups = await gh.daily_rollup(
            "total-calories",
            start_local=datetime(2026, 11, 1, 0, 0, tzinfo=tz),
            end_local=datetime(2026, 11, 10, 0, 0, tzinfo=tz),
            page_size=14,
        )
        assert (
            len(rollups) == 2
            and rollup_bodies[0]["pageSize"] == 14
            and "pageToken" not in rollup_bodies[0]
            and rollup_bodies[1]["pageToken"] == "p2"
        )
        exercises = await gh.reconcile("exercise", filter_expr=None, page_size=100)
        assert (
            len(exercises) == 2
            and reconcile_params[0]["pageSize"] == "25"
            and "filter" not in reconcile_params[0]
            and reconcile_params[1]["pageToken"] == "e2"
        )


def _full_v4_routes() -> dict[str, dict[str, object]]:
    dec3 = {"date": {"year": 2026, "month": 12, "day": 3}}
    return {
        "/nutrition-log/dataPoints:dailyRollUp": {
            "rollupDataPoints": [
                {
                    "civilStartTime": dec3,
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
        "/hydration-log/dataPoints:dailyRollUp": {
            "rollupDataPoints": [
                {
                    "civilStartTime": dec3,
                    "hydrationLog": {"amountConsumed": {"millilitersSum": 2500}},
                }
            ]
        },
        "/steps/dataPoints:dailyRollUp": {
            "rollupDataPoints": [{"civilStartTime": dec3, "steps": {"countSum": "9200"}}]
        },
        "/active-energy-burned/dataPoints:dailyRollUp": {
            "rollupDataPoints": [{"civilStartTime": dec3, "activeEnergyBurned": {"kcalSum": 540.0}}]
        },
        "/total-calories/dataPoints:dailyRollUp": {
            "rollupDataPoints": [{"civilStartTime": dec3, "totalCalories": {"kcalSum": 2450.0}}]
        },
        "/active-zone-minutes/dataPoints:dailyRollUp": {
            "rollupDataPoints": [
                {
                    "civilStartTime": dec3,
                    "activeZoneMinutes": {
                        "sumInFatBurnHeartZone": "25",
                        "sumInCardioHeartZone": "18",
                        "sumInPeakHeartZone": "4",
                    },
                }
            ]
        },
        "/sedentary-period/dataPoints:dailyRollUp": {
            "rollupDataPoints": [
                {"civilStartTime": dec3, "sedentaryPeriod": {"durationSum": "21600s"}}
            ]
        },
        "/sleep/dataPoints:reconcile": {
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
        "/exercise/dataPoints:reconcile": {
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
        "/nutrition-log/dataPoints:reconcile": {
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
        "/daily-resting-heart-rate/dataPoints:reconcile": {
            "dataPoints": [
                {"dailyRestingHeartRate": {"date": dec3["date"], "beatsPerMinute": "58"}}
            ]
        },
        "/daily-heart-rate-variability/dataPoints:reconcile": {
            "dataPoints": [
                {
                    "dailyHeartRateVariability": {
                        "date": dec3["date"],
                        "averageHeartRateVariabilityMilliseconds": 46.4,
                    }
                }
            ]
        },
        "/daily-vo2-max/dataPoints:reconcile": {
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
        "/weight/dataPoints:reconcile": {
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
        "/body-fat/dataPoints:reconcile": {
            "dataPoints": [
                {
                    "bodyFat": {
                        "percentage": 19.4,
                        "sampleTime": {"physicalTime": "2026-12-03T11:00:00Z"},
                    }
                }
            ]
        },
        "/height/dataPoints:reconcile": {
            "dataPoints": [
                {
                    "height": {
                        "heightMillimeters": "1800",
                        "sampleTime": {"physicalTime": "2026-11-01T11:00:00Z"},
                    }
                }
            ]
        },
    }


@pytest.mark.asyncio
async def test_full_v4_daily_nutrition_activity_and_sleep_summary(tmp_path: Path) -> None:
    """Verify parsing of v4 nutrition, calories, AZM, sedentary duration, and sleep."""
    tz = ZoneInfo("America/Sao_Paulo")
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(_make_route_handler(_full_v4_routes()))
    ) as http_client:
        _settings, _db, gh_client = await make_connected_gh_db(
            tmp_path,
            http_client=http_client,
            access_token="valid-access",
            refresh_token="refresh-tok",
            expires_in_seconds=3600,
            scope="all",
        )
        daily = await get_daily_summary(
            gh_client.for_user(777), target_date=date(2026, 12, 3), tz=tz
        )

    assert (
        daily.calories_consumed_kcal,
        daily.sugar_grams,
        daily.saturated_fat_grams,
        daily.sodium_mg,
    ) == (1900.0, 35.0, 14.0, 1950.0)
    assert (daily.total_calories_kcal, daily.active_calories_kcal, daily.steps) == (
        2450.0,
        540.0,
        9200,
    )
    assert daily.calorie_balance_kcal == pytest.approx(-550.0)
    assert (
        daily.active_zone_minutes,
        daily.azm_fat_burn,
        daily.azm_cardio,
        daily.azm_peak,
        daily.sedentary_minutes,
    ) == (47, 25, 18, 4, 360)
    assert (
        daily.sleep_sessions[0].bedtime_local,
        daily.sleep_sessions[0].wake_time_local,
        daily.sleep_sessions[0].efficiency_pct,
    ) == ("23:00", "07:00", 88)


@pytest.mark.asyncio
async def test_full_v4_daily_exercise_meals_vitals_and_body_snapshot(tmp_path: Path) -> None:
    """Verify parsing of v4 exercise metrics, meals, vitals, and BodyMetricsSnapshot."""
    tz = ZoneInfo("America/Sao_Paulo")
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(_make_route_handler(_full_v4_routes()))
    ) as http_client:
        _settings, _db, gh_client = await make_connected_gh_db(
            tmp_path,
            http_client=http_client,
            access_token="valid-access",
            refresh_token="refresh-tok",
            expires_in_seconds=3600,
            scope="all",
        )
        daily = await get_daily_summary(
            gh_client.for_user(777), target_date=date(2026, 12, 3), tz=tz
        )

    ex = daily.exercises[0]
    assert (
        ex.duration_minutes,
        ex.active_duration_minutes,
        ex.calories_kcal,
        ex.distance_km,
        ex.avg_heart_rate_bpm,
        ex.active_zone_minutes,
        ex.notes,
    ) == (60, 40, 480.0, 5.25, 152, 42, "Jogo intenso")
    assert len(daily.meals) == 1 and (
        daily.meals[0].time_label,
        daily.meals[0].food_name,
        daily.meals[0].sodium_mg,
    ) == ("12:30", "Prato Executivo", 900.0)
    assert (
        daily.resting_heart_rate_bpm,
        daily.hrv_ms,
        daily.weight_kg,
        daily.body_fat_pct,
    ) == (58, 46.4, 80.0, 19.4)
    assert daily.body_snapshot is not None
    assert (
        daily.body_snapshot.latest_weight_kg,
        daily.body_snapshot.weight_7d_avg_kg,
        daily.body_snapshot.weight_30d_delta_kg,
    ) == (80.0, 80.0, -2.0)
    assert (
        daily.body_snapshot.height_cm,
        daily.body_snapshot.bmi,
        daily.body_snapshot.latest_vo2_max,
        daily.body_snapshot.latest_cardio_fitness_level,
    ) == (180.0, 24.7, 44.2, "Good")


@pytest.mark.asyncio
async def test_full_v4_range_summary_averages(tmp_path: Path) -> None:
    """Verify weekly range summary averages across all v4 metrics."""
    tz = ZoneInfo("America/Sao_Paulo")
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(_make_route_handler(_full_v4_routes()))
    ) as http_client:
        _settings, _db, gh_client = await make_connected_gh_db(
            tmp_path,
            http_client=http_client,
            access_token="valid-access",
            refresh_token="refresh-tok",
            expires_in_seconds=3600,
            scope="all",
        )
        weekly = await get_health_range_summary(
            gh_client.for_user(777),
            start_date=date(2026, 12, 2),
            end_date=date(2026, 12, 3),
            tz=tz,
        )

    assert (
        weekly.avg_total_calories_kcal == 2450.0
        and weekly.avg_calorie_balance_kcal == pytest.approx(-550.0)
    )
    assert (
        weekly.avg_resting_heart_rate_bpm,
        weekly.avg_hrv_ms,
        weekly.avg_active_zone_minutes,
        weekly.avg_sedentary_minutes,
    ) == (58.0, 46.4, 23, 180)


def _make_core_403_fixture() -> tuple[dict[str, dict[str, object]], tuple[str, ...]]:
    dec3 = {"date": {"year": 2026, "month": 12, "day": 3}}
    ok_routes: dict[str, dict[str, object]] = {
        "/nutrition-log/dataPoints:dailyRollUp": {
            "rollupDataPoints": [
                {"civilStartTime": dec3, "nutritionLog": {"energy": {"kcalSum": 1500}}}
            ]
        },
        "/hydration-log/dataPoints:dailyRollUp": {
            "rollupDataPoints": [
                {
                    "civilStartTime": dec3,
                    "hydrationLog": {"amountConsumed": {"millilitersSum": 1800}},
                }
            ]
        },
        "/total-calories/dataPoints:dailyRollUp": {
            "rollupDataPoints": [{"civilStartTime": dec3, "totalCalories": {"kcalSum": 2200}}]
        },
    }
    forbidden_suffixes = (
        "/weight/dataPoints:reconcile",
        "/body-fat/dataPoints:reconcile",
        "/height/dataPoints:reconcile",
        "/daily-resting-heart-rate/dataPoints:reconcile",
        "/daily-heart-rate-variability/dataPoints:reconcile",
        "/daily-vo2-max/dataPoints:reconcile",
    )
    return ok_routes, forbidden_suffixes


def _make_ok_or_403_handler(
    ok_routes: dict[str, dict[str, object]],
    forbidden_suffixes: tuple[str, ...],
    called_paths: list[str],
):
    def handler(request: httpx2.Request) -> httpx2.Response:
        called_paths.append(request.url.path)
        for suffix, payload in ok_routes.items():
            if request.url.path.endswith(suffix):
                return httpx2.Response(200, json=payload)
        if request.url.path.endswith(forbidden_suffixes):
            return httpx2.Response(403, json={"error": "insufficient_scope"})
        return httpx2.Response(200, json={})

    return handler


@pytest.mark.asyncio
async def test_daily_summary_degrades_gracefully_on_optional_403(tmp_path: Path) -> None:
    """HTTP 403 on optional scopes degrades cleanly without failing daily summary."""
    ok_routes, forbidden_suffixes = _make_core_403_fixture()
    tz = ZoneInfo("America/Sao_Paulo")
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(_make_ok_or_403_handler(ok_routes, forbidden_suffixes, []))
    ) as http_client:
        _settings, _db, gh_client = await make_connected_gh_db(
            tmp_path,
            http_client=http_client,
            access_token="valid-access",
            refresh_token="refresh-tok",
            expires_in_seconds=3600,
            scope="core",
        )
        daily = await get_daily_summary(
            gh_client.for_user(777), target_date=date(2026, 12, 3), tz=tz
        )

    assert daily.calories_consumed_kcal == 1500.0 and daily.calorie_balance_kcal == pytest.approx(
        -700.0
    )
    assert (
        daily.body_snapshot is None
        and daily.resting_heart_rate_bpm is None
        and daily.hrv_ms is None
        and daily.vo2_max is None
    )


@pytest.mark.asyncio
async def test_today_meal_context_issues_four_calls_and_handles_unauth(tmp_path: Path) -> None:
    """get_today_meal_context issues only 4 API calls and returns None when unauthenticated."""
    ok_routes, forbidden_suffixes = _make_core_403_fixture()
    called_paths: list[str] = []
    tz = ZoneInfo("America/Sao_Paulo")
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(
            _make_ok_or_403_handler(ok_routes, forbidden_suffixes, called_paths)
        )
    ) as http_client:
        _settings, _db, gh_client = await make_connected_gh_db(
            tmp_path,
            http_client=http_client,
            access_token="valid-access",
            refresh_token="refresh-tok",
            expires_in_seconds=3600,
            scope="core",
        )
        meal_ctx = await get_today_meal_context(
            gh_client.for_user(777), target_date=date(2026, 12, 3), tz=tz
        )

    assert meal_ctx is not None and (
        meal_ctx.calories_consumed_kcal,
        meal_ctx.hydration_ml,
        meal_ctx.total_calories_kcal,
    ) == (1500.0, 1800.0, 2200.0)
    assert meal_ctx.calorie_balance_kcal == pytest.approx(-700.0)
    assert set(called_paths) == {
        *("/v4/users/me/dataTypes" + s for s in ok_routes),
        "/v4/users/me/dataTypes/exercise/dataPoints:reconcile",
    }
    assert len(called_paths) == 4

    unauth_db = Database(tmp_path / "unauth.db", encryption_key=TEST_FERNET_KEY)
    await unauth_db.init()
    unauth_gh = GoogleHealthClient(
        make_test_settings(tmp_path, database_path=tmp_path / "unauth.db"), unauth_db
    )
    try:
        assert (
            await get_today_meal_context(
                unauth_gh.for_user(777), target_date=date(2026, 12, 3), tz=tz
            )
            is None
        )
    finally:
        await unauth_gh.close()


@pytest.mark.asyncio
async def test_401_forces_refresh_and_persistent_401_raises_auth_error(tmp_path: Path) -> None:
    """HTTP 401 forces refresh even when local expires_at is future; persistent 401 raises AuthError."""
    from app.google_health.scoped import GoogleHealthAuthError

    db = Database(tmp_path / "test401.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(777)
    await db.save_oauth_tokens(
        777,
        access_token="stale-rejected-token",
        refresh_token="refresh-123",
        expires_in_seconds=3600,
        scope="all",
    )

    refresh_calls = 0

    def handler_recovers(request: httpx2.Request) -> httpx2.Response:
        nonlocal refresh_calls
        if request.url.path == "/token":
            refresh_calls += 1
            return httpx2.Response(
                200, json={"access_token": "fresh-token", "expires_in": 3600, "scope": "all"}
            )
        if request.headers.get("Authorization") == "Bearer stale-rejected-token":
            return httpx2.Response(401, json={"error": "unauthenticated"})
        return httpx2.Response(200, json={"rollupDataPoints": [{"steps": {"countSum": 10}}]})

    tz = ZoneInfo("UTC")
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler_recovers)) as http_client:
        gh = GoogleHealthClient(
            make_test_settings(tmp_path, database_path=tmp_path / "test401.db"),
            db,
            http_client=http_client,
        ).for_user(777)
        pts = await gh.daily_rollup(
            "steps",
            start_local=datetime(2026, 12, 1, 0, 0, tzinfo=tz),
            end_local=datetime(2026, 12, 2, 0, 0, tzinfo=tz),
        )
        assert refresh_calls == 1
        assert len(pts) == 1

    # Persistent 401 after refresh must raise GoogleHealthAuthError, never GoogleHealthAPIError
    def handler_always_401(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            return httpx2.Response(
                200, json={"access_token": "still-bad", "expires_in": 3600, "scope": "all"}
            )
        return httpx2.Response(401, json={"error": "unauthenticated"})

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler_always_401)
    ) as http_client:
        gh = GoogleHealthClient(
            make_test_settings(tmp_path, database_path=tmp_path / "test401.db"),
            db,
            http_client=http_client,
        ).for_user(777)
        with pytest.raises(GoogleHealthAuthError):
            await gh.daily_rollup(
                "steps",
                start_local=datetime(2026, 12, 1, 0, 0, tzinfo=tz),
                end_local=datetime(2026, 12, 2, 0, 0, tzinfo=tz),
            )


@pytest.mark.asyncio
async def test_refresh_does_not_resurrect_deleted_oauth_tokens(tmp_path: Path) -> None:
    """If tokens were deleted before acquiring refresh lock, refresh raises not_connected."""
    from app.google_health.scoped import GoogleHealthAuthError

    db = Database(tmp_path / "deltok.db", encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(777)
    await db.save_oauth_tokens(
        777, access_token="old", refresh_token="ref", expires_in_seconds=60, scope="all"
    )
    stale_record = await db.get_oauth_tokens(777)
    assert stale_record is not None
    await db.delete_oauth_tokens(777)

    gh = GoogleHealthClient(
        make_test_settings(tmp_path, database_path=tmp_path / "deltok.db"),
        db,
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda _r: httpx2.Response(200, json={}))
        ),
    )
    try:
        with pytest.raises(GoogleHealthAuthError) as exc_info:
            await gh._refresh_access_token(stale_record)
        assert exc_info.value.error_key == "not_connected"
        assert await db.get_oauth_tokens(777) is None
    finally:
        await gh.close()


@pytest.mark.asyncio
async def test_daily_rollup_chunks_total_calories_to_14_day_windows_and_no_post_retry(
    tmp_path: Path,
) -> None:
    """30-day total-calories rollups split into <=14-day chunks; POST writes never retry on 502."""
    from app.google_health.scoped import GoogleHealthAPIError

    _settings, _db, gh_client = await make_connected_gh_db(
        tmp_path,
        access_token="tok",
        refresh_token="ref",
        expires_in_seconds=3600,
        scope="all",
    )

    chunk_spans: list[tuple[str, str]] = []
    post_attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal post_attempts
        if request.url.path.endswith("/total-calories/dataPoints:dailyRollUp"):
            body = json.loads(request.content.decode("utf-8"))
            s = body["range"]["start"]["date"]
            e = body["range"]["end"]["date"]
            chunk_spans.append(
                (
                    f"{s['year']}-{s['month']:02d}-{s['day']:02d}",
                    f"{e['year']}-{e['month']:02d}-{e['day']:02d}",
                )
            )
            return httpx2.Response(
                200, json={"rollupDataPoints": [{"totalCalories": {"kcalSum": 2000}}]}
            )
        if request.url.path.endswith("/nutrition-log/dataPoints"):
            post_attempts += 1
            return httpx2.Response(502, text="Bad Gateway")
        return httpx2.Response(404)

    tz = ZoneInfo("UTC")
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        gh_client._http = http_client
        gh = gh_client.for_user(777)
        pts = await gh.daily_rollup(
            "total-calories",
            start_local=datetime(2026, 11, 1, 0, 0, tzinfo=tz),
            end_local=datetime(2026, 12, 1, 0, 0, tzinfo=tz),
        )
        assert len(chunk_spans) == 3
        assert len(pts) == 3

        with pytest.raises(GoogleHealthAPIError):
            await gh.create_nutrition_log({"nutritionLog": {}})
        assert post_attempts == 1


@pytest.mark.asyncio
async def test_create_nutrition_log_handles_null_response_field(tmp_path: Path) -> None:
    """create_nutrition_log raises GoogleHealthAPIError (not AttributeError) when response is null."""
    from app.google_health.scoped import GoogleHealthAPIError

    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"done": True, "response": None})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        _settings, _db, gh_client = await make_connected_gh_db(
            tmp_path,
            http_client=http_client,
            access_token="tok",
            refresh_token="ref",
            expires_in_seconds=3600,
            scope="s",
        )
        gh = gh_client.for_user(777)
        with pytest.raises(
            GoogleHealthAPIError, match="Unexpected response creating nutrition-log"
        ):
            await gh.create_nutrition_log({"nutritionLog": {}})


def test_build_session_interval_dst_safe_and_compact_7d_food_dedup() -> None:
    """build_session_interval uses UTC duration across DST transitions and compact_7d deduplicates >35-char names."""
    from app.ai.context import compact_7d_nutrition_history
    from app.google_health.models import build_session_interval
    from app.google_health.parsers import parse_meal_log_point

    ny = ZoneInfo("America/New_York")
    # Fall-back: 2026-11-01 01:50 EDT (-04:00) + 20m -> 06:10Z (01:10 EST -05:00)
    fallback_start = datetime(2026, 11, 1, 1, 50, tzinfo=ny, fold=0)
    iv = build_session_interval(fallback_start, ny, duration_minutes=20)
    start_dt = datetime.fromisoformat(iv["startTime"])
    end_dt = datetime.fromisoformat(iv["endTime"])
    assert int((end_dt - start_dt).total_seconds()) == 20 * 60
    assert iv["startUtcOffset"] == "-14400s"
    assert iv["endUtcOffset"] == "-18000s"

    long_name = "Homemade Grilled Chicken Breast With Quinoa And Avocado Salad"
    points = [
        {
            "nutritionLog": {
                "foodDisplayName": long_name,
                "energy": {"kcal": 400},
                "interval": {
                    "civilStartTime": {
                        "date": {"year": 2026, "month": 12, "day": 1},
                        "time": {"hours": 12, "minutes": 0},
                    }
                },
            }
        },
        {
            "nutritionLog": {
                "foodDisplayName": long_name,
                "energy": {"kcal": 400},
                "interval": {
                    "civilStartTime": {
                        "date": {"year": 2026, "month": 12, "day": 1},
                        "time": {"hours": 19, "minutes": 0},
                    }
                },
            }
        },
    ]
    parsed = [item for p in points if (item := parse_meal_log_point(p, ny)) is not None]
    compacted = compact_7d_nutrition_history(parsed, target_date=date(2026, 12, 4))
    assert compacted.count(long_name[:35]) == 1


@pytest.mark.asyncio
async def test_request_401_on_final_retry_attempt_still_retries_with_refreshed_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """HTTP 401 landing after two transient 503 retries still refreshes once and retries."""
    from unittest.mock import AsyncMock

    monkeypatch.setattr("app.google_health.client.asyncio.sleep", AsyncMock())

    api_statuses = iter([503, 503, 401, 200])
    seen_auth_headers: list[str] = []
    refresh_calls = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal refresh_calls
        if request.url.path == "/token":
            refresh_calls += 1
            return httpx2.Response(
                200, json={"access_token": "refreshed-token", "expires_in": 3600, "scope": "all"}
            )
        seen_auth_headers.append(request.headers.get("Authorization", ""))
        status = next(api_statuses)
        if status == 200:
            return httpx2.Response(200, json={"rollupDataPoints": [{"steps": {"countSum": 42}}]})
        return httpx2.Response(status, json={"error": f"status-{status}"})

    tz = ZoneInfo("UTC")
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        _settings, _db, gh_client = await make_connected_gh_db(
            tmp_path,
            http_client=http_client,
            access_token="stale-token",
            refresh_token="refresh-tok",
            expires_in_seconds=3600,
            scope="all",
        )
        pts = await gh_client.for_user(777).daily_rollup(
            "steps",
            start_local=datetime(2026, 12, 1, 0, 0, tzinfo=tz),
            end_local=datetime(2026, 12, 2, 0, 0, tzinfo=tz),
        )

    assert refresh_calls == 1
    assert seen_auth_headers == [
        "Bearer stale-token",
        "Bearer stale-token",
        "Bearer stale-token",
        "Bearer refreshed-token",
    ]
    assert pts == [{"steps": {"countSum": 42}}]


@pytest.mark.asyncio
async def test_client_wraps_invalid_json_in_domain_error(tmp_path: Path) -> None:
    """Invalid or non-object JSON bodies on 200 responses raise domain errors."""
    from app.google_health.scoped import GoogleHealthAPIError, GoogleHealthAuthError

    tz = ZoneInfo("UTC")
    for idx, body in enumerate((b"<html>bad gateway</html>", b"[]", b"null")):
        case_dir = tmp_path / f"case_{idx}"
        case_dir.mkdir()

        def _handler(_request: httpx2.Request, raw: bytes = body) -> httpx2.Response:
            return httpx2.Response(200, content=raw)

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(_handler)) as http_client:
            _settings, db, gh_client = await make_connected_gh_db(
                case_dir,
                http_client=http_client,
                access_token="expired-token",
                refresh_token="refresh-tok",
                expires_in_seconds=-60,
                scope="all",
            )
            stale_record = await db.get_oauth_tokens(777)
            assert stale_record is not None
            with pytest.raises(GoogleHealthAuthError) as auth_exc:
                await gh_client._refresh_access_token(stale_record)
            assert auth_exc.value.error_key == "missing_access_token"

            await db.save_oauth_tokens(
                777,
                access_token="valid-token",
                refresh_token="refresh-tok",
                expires_in_seconds=3600,
                scope="all",
            )
            with pytest.raises(GoogleHealthAPIError) as api_exc:
                await gh_client.for_user(777).daily_rollup(
                    "steps",
                    start_local=datetime(2026, 12, 1, 0, 0, tzinfo=tz),
                    end_local=datetime(2026, 12, 2, 0, 0, tzinfo=tz),
                )
            assert api_exc.value.status_code == 200
            assert "Invalid JSON" in api_exc.value.message


@pytest.mark.asyncio
async def test_range_summary_partial_403_does_not_mask_total_outage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A 403 on weight must not mask 500 errors across every other attempted query."""
    from unittest.mock import AsyncMock

    from app.google_health.scoped import GoogleHealthAPIError

    monkeypatch.setattr("app.google_health.client.asyncio.sleep", AsyncMock())

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/weight/dataPoints:reconcile"):
            return httpx2.Response(403, json={"error": "insufficient_scope"})
        return httpx2.Response(500, json={"error": "internal_outage"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        _settings, _db, gh_client = await make_connected_gh_db(
            tmp_path,
            http_client=http_client,
            access_token="valid-token",
            refresh_token="refresh-tok",
            expires_in_seconds=3600,
            scope="all",
        )
        with pytest.raises(GoogleHealthAPIError) as exc_info:
            await get_health_range_summary(
                gh_client.for_user(777),
                start_date=date(2026, 12, 1),
                end_date=date(2026, 12, 3),
                tz=ZoneInfo("UTC"),
            )
    assert exc_info.value.status_code == 500


@pytest.mark.asyncio
async def test_gather_cancels_siblings_immediately_on_auth_or_cancelled_error() -> None:
    """Fast auth errors and outer cancellations cancel slow sibling tasks immediately."""
    import asyncio
    import time

    from app.google_health.queries import _gather_cancelling_on_auth_error
    from app.google_health.scoped import GoogleHealthAuthError

    slow_cancelled = asyncio.Event()

    async def slow_task() -> list[dict[str, object]]:
        try:
            await asyncio.sleep(1.5)
        except asyncio.CancelledError:
            slow_cancelled.set()
            raise
        return []

    async def fast_auth_error() -> list[dict[str, object]]:
        await asyncio.sleep(0.01)
        raise GoogleHealthAuthError("expired", error_key="session_expired")

    start = time.monotonic()
    with pytest.raises(GoogleHealthAuthError):
        await _gather_cancelling_on_auth_error(
            {
                "slow": slow_task(),
                "auth_fail": fast_auth_error(),
            }
        )
    elapsed = time.monotonic() - start
    assert slow_cancelled.is_set()
    assert elapsed < 1.0

    outer_slow_started = asyncio.Event()
    outer_slow_cancelled = asyncio.Event()
    outer_sibling_cancelled = asyncio.Event()

    async def outer_slow_task(
        cancelled_evt: asyncio.Event, *, signal_started: bool = False
    ) -> list[dict[str, object]]:
        if signal_started:
            outer_slow_started.set()
        try:
            await asyncio.sleep(1.5)
        except asyncio.CancelledError:
            cancelled_evt.set()
            raise
        return []

    wrapper = asyncio.create_task(
        _gather_cancelling_on_auth_error(
            {
                "slow_1": outer_slow_task(outer_slow_cancelled, signal_started=True),
                "slow_2": outer_slow_task(outer_sibling_cancelled),
            }
        )
    )
    await outer_slow_started.wait()
    wrapper.cancel()
    with pytest.raises(asyncio.CancelledError):
        await wrapper
    assert outer_slow_cancelled.is_set()
    assert outer_sibling_cancelled.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_body", [b"null", b"[]", b"<html>bad"])
async def test_verify_account_linked_rejects_non_object_and_invalid_json(
    tmp_path: Path,
    raw_body: bytes,
) -> None:
    """verify_account_linked raises GoogleHealthAPIError on non-object or invalid JSON bodies."""
    from app.google_health.scoped import GoogleHealthAPIError

    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=raw_body, headers={"content-type": "application/json"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        _settings, _db, gh_client = await make_connected_gh_db(
            tmp_path,
            http_client=http_client,
            access_token="valid-token",
            refresh_token="refresh-tok",
            expires_in_seconds=3600,
            scope="all",
        )
        with pytest.raises(GoogleHealthAPIError) as exc_info:
            await gh_client.verify_account_linked("valid-token")
    assert exc_info.value.status_code == 200
    assert "Invalid JSON" in str(exc_info.value)
