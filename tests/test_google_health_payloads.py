from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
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
from app.google_health.queries import get_health_range_summary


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
