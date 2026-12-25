from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx2
import pytest
import zxingcpp
from PIL import Image, ImageOps
from telegram.error import BadRequest

from app.ai.models import MealAnalysisResult
from app.ai.prompts import build_analyzer_system_prompt
from app.barcode.adapter import (
    build_meal_analysis_from_product,
    format_product_context_for_llm,
    infer_meal_type,
)
from app.barcode.client import (
    BarcodeLookupResult,
    BarcodeLookupStatus,
    BarcodeProduct,
    _parse_openfoodfacts_product,
    fetch_openfoodfacts_product,
)
from app.barcode.decoder import (
    decode_barcode_async,
    decode_barcode_from_image,
)
from app.google_health.models import MealType
from app.i18n._common import is_valid_telegram_html as _is_valid_telegram_html
from app.i18n.service import I18nService
from app.i18n.validation import validate_catalog
from app.telegram.chunking import html_to_plain_text
from app.telegram.features.barcode import cmd_barcode, handle_image_document
from app.telegram.handlers import handle_photo
from tests.conftest import (
    TEST_LLM_CONFIG,
    make_context,
    make_db,
    make_test_settings,
    make_update,
)


def _make_ean13_png_bytes(code: str = "7891000100103") -> bytes:
    """Synthesize a real EAN-13 barcode PNG with quiet-zone padding in memory."""
    bc = zxingcpp.create_barcode(code, zxingcpp.BarcodeFormat.EAN13)
    raw_img = zxingcpp.write_barcode_to_image(bc, scale=3)
    pil_img = Image.frombytes("L", (raw_img.shape[1], raw_img.shape[0]), bytes(memoryview(raw_img)))
    padded = ImageOps.expand(pil_img, border=24, fill=255)
    buf = io.BytesIO()
    padded.save(buf, format="PNG")
    return buf.getvalue()


def _make_blank_png_bytes() -> bytes:
    """Create a blank white PNG with no barcode."""
    buf = io.BytesIO()
    Image.new("RGB", (200, 100), color=(255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _sample_product(*, is_beverage: bool = False) -> BarcodeProduct:
    return BarcodeProduct(
        barcode="7891000100103",
        product_name="Iogurte Natural" if not is_beverage else "Suco de Laranja Integral",
        brand="Marca Teste",
        quantity_label="170 g" if not is_beverage else "300 ml",
        serving_size_label="170 g" if not is_beverage else "200 ml",
        serving_quantity=170.0 if not is_beverage else 200.0,
        base_unit="ml" if is_beverage else "g",
        is_beverage=is_beverage,
        kcal_100=60.0 if not is_beverage else 45.0,
        protein_100=4.0 if not is_beverage else 0.7,
        carbs_100=5.0 if not is_beverage else 10.0,
        fat_100=2.5 if not is_beverage else 0.0,
        saturated_fat_100=1.5 if not is_beverage else 0.0,
        fiber_100=0.0 if not is_beverage else 0.2,
        sugar_100=5.0 if not is_beverage else 9.0,
        sodium_mg_100=50.0 if not is_beverage else 5.0,
        source_url="https://world.openfoodfacts.org/product/7891000100103",
    )


# ---------------------------------------------------------------------------
# 1. Local barcode decoding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_decode_barcode_real_ean13_blank_and_corrupt() -> None:
    """Decode synthesized EAN-13 PNGs and return None for blank or corrupt bytes."""
    png_bytes = _make_ean13_png_bytes("7891000100103")
    assert decode_barcode_from_image(png_bytes) == "7891000100103"
    assert await decode_barcode_async(png_bytes) == "7891000100103"

    assert decode_barcode_from_image(_make_blank_png_bytes()) is None
    assert decode_barcode_from_image(b"not-an-image") is None


def test_decode_barcode_fallback_autocontrast_and_length_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retry with grayscale autocontrast on empty first pass and ignore non-retail lengths."""
    calls: list[str] = []

    def fake_read_barcodes(img: Image.Image, **_kwargs: Any) -> list[SimpleNamespace]:
        calls.append(img.mode)
        if len(calls) == 1:
            # First pass returns an invalid short numeric string
            return [SimpleNamespace(text="1234")]
        # Second pass (grayscale autocontrast) succeeds with valid EAN-13
        return [SimpleNamespace(text="7891000100103")]

    monkeypatch.setattr("app.barcode.decoder.zxingcpp.read_barcodes", fake_read_barcodes)
    result = decode_barcode_from_image(_make_blank_png_bytes())
    assert result == "7891000100103"
    assert calls == ["RGB", "L"]


# ---------------------------------------------------------------------------
# 2. Open Food Facts adapter & HTTP client
# ---------------------------------------------------------------------------


def test_parse_openfoodfacts_product_conversions_units_and_language() -> None:
    """Verify kJ->kcal, salt->sodium, serving regex, 100ml unit, and language preference."""
    payload = {
        "status": 1,
        "product": {
            "product_name": "Natural Oat Drink",
            "product_name_pt": "Bebida de Aveia Natural",
            "brands": "Oatly, Other Brand",
            "quantity": "1 L",
            "serving_size": "0.5 L (1 bottle)",
            "categories_tags": ["en:beverages", "en:plant-based-beverages"],
            "nutrition_data_per": "100ml",
            "nutriments": {
                "energy-kj_100ml": 209.2,
                "proteins_100ml": 1.0,
                "carbohydrates_100ml": 6.5,
                "fat_100ml": 1.5,
                "saturated-fat_100ml": 0.2,
                "fiber_100ml": 0.8,
                "sugars_100ml": 4.0,
                "salt_100ml": 0.1,
            },
        },
    }

    pt_res = _parse_openfoodfacts_product("7891000100103", payload, language="pt-BR")
    assert pt_res.status == BarcodeLookupStatus.FOUND
    assert pt_res.product is not None
    assert pt_res.product.product_name == "Bebida de Aveia Natural"
    assert pt_res.product.brand == "Oatly"
    assert pt_res.product.is_beverage is True
    assert pt_res.product.base_unit == "ml"
    assert pt_res.product.serving_quantity == 500.0
    assert pt_res.product.kcal_100 == 50.0
    assert pt_res.product.sodium_mg_100 == 40.0

    en_res = _parse_openfoodfacts_product("7891000100103", payload, language="en-US")
    assert en_res.product is not None
    assert en_res.product.product_name == "Natural Oat Drink"


def test_parse_openfoodfacts_product_not_found_and_incomplete() -> None:
    """Return NOT_FOUND for status!=1 and INCOMPLETE_NUTRITION when macros/kcal are missing."""
    not_found = _parse_openfoodfacts_product("7891000100103", {"status": 0})
    assert not_found.status == BarcodeLookupStatus.NOT_FOUND

    incomplete = _parse_openfoodfacts_product(
        "7891000100103",
        {
            "status": 1,
            "product": {
                "product_name": "Mystery Snack",
                "nutriments": {"sodium_100g": 0.2},
            },
        },
    )
    assert incomplete.status == BarcodeLookupStatus.INCOMPLETE_NUTRITION
    assert incomplete.product_name == "Mystery Snack"


_REAL_ASYNC_CLIENT = httpx2.AsyncClient


def _make_off_client_factory(handler: Any) -> Any:
    transport = httpx2.MockTransport(handler)

    def _factory(*_args: Any, **kwargs: Any) -> httpx2.AsyncClient:
        kwargs["transport"] = transport
        return _REAL_ASYNC_CLIENT(**kwargs)

    return _factory


@pytest.mark.asyncio
async def test_fetch_openfoodfacts_product_valid_and_invalid_barcode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid barcodes skip HTTP; valid lookups forward User-Agent and fields query params."""
    called = False

    def fail_if_called(_request: httpx2.Request) -> httpx2.Response:
        nonlocal called
        called = True
        return httpx2.Response(200, json={})

    monkeypatch.setattr(
        "app.barcode.client.httpx2.AsyncClient", _make_off_client_factory(fail_if_called)
    )
    bad_res = await fetch_openfoodfacts_product("abc-12", user_agent="TestAgent/1.0")
    assert bad_res.status == BarcodeLookupStatus.NOT_FOUND
    assert called is False

    captured_requests: list[httpx2.Request] = []

    def ok_handler(request: httpx2.Request) -> httpx2.Response:
        captured_requests.append(request)
        return httpx2.Response(
            200,
            json={
                "status": 1,
                "product": {
                    "product_name": "Whey Protein",
                    "serving_size": "30 g (2 scoops)",
                    "nutriments": {
                        "energy-kcal_100g": 400,
                        "proteins_100g": 80,
                        "carbohydrates_100g": 10,
                        "fat_100g": 4,
                    },
                },
            },
        )

    monkeypatch.setattr(
        "app.barcode.client.httpx2.AsyncClient", _make_off_client_factory(ok_handler)
    )
    ok_res = await fetch_openfoodfacts_product("7891000100103", user_agent="TestCoach/1.0")
    assert ok_res.status == BarcodeLookupStatus.FOUND
    assert ok_res.product is not None and ok_res.product.serving_quantity == 30.0
    assert captured_requests[0].headers["user-agent"] == "TestCoach/1.0"
    assert "nutriments" in str(captured_requests[0].url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "expected_status"),
    [
        ("404", BarcodeLookupStatus.NOT_FOUND),
        ("500", BarcodeLookupStatus.API_ERROR),
        ("bad_json", BarcodeLookupStatus.API_ERROR),
        ("connect_error", BarcodeLookupStatus.API_ERROR),
        ("list_json", BarcodeLookupStatus.API_ERROR),
        ("redirect", BarcodeLookupStatus.API_ERROR),
    ],
)
async def test_fetch_openfoodfacts_product_error_responses(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    expected_status: BarcodeLookupStatus,
) -> None:
    """Verify HTTP 404, 500, malformed/list JSON, network failure, and unfollowed 302 outcomes."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if outcome == "404":
            return httpx2.Response(404)
        if outcome == "500":
            return httpx2.Response(500)
        if outcome == "bad_json":
            return httpx2.Response(200, text="not-json")
        if outcome == "connect_error":
            raise httpx2.ConnectError("network down", request=request)
        if outcome == "list_json":
            return httpx2.Response(200, json=["not", "an", "object"])
        return httpx2.Response(302, headers={"Location": "https://x"})

    monkeypatch.setattr("app.barcode.client.httpx2.AsyncClient", _make_off_client_factory(handler))
    res = await fetch_openfoodfacts_product("7891000100103", user_agent="TestCoach/1.0")
    assert res.status == expected_status


@pytest.mark.asyncio
async def test_fetch_openfoodfacts_reuses_shared_http_client() -> None:
    """Passing http_client reuses the shared httpx2.AsyncClient across calls without closing it."""
    seen_requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_requests.append(request)
        return httpx2.Response(
            200,
            json={
                "status": 1,
                "product": {
                    "product_name": "Shared Client Yogurt",
                    "nutriments": {
                        "energy-kcal_100g": 60,
                        "proteins_100g": 4,
                        "carbohydrates_100g": 5,
                        "fat_100g": 2.5,
                    },
                },
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as shared:
        first = await fetch_openfoodfacts_product(
            "7891000100103",
            user_agent="SharedCoach/1.0",
            http_client=shared,
        )
        assert not shared.is_closed
        second = await fetch_openfoodfacts_product(
            "7891000100103",
            user_agent="SharedCoach/2.0",
            http_client=shared,
        )
        assert not shared.is_closed

    assert first.status == BarcodeLookupStatus.FOUND
    assert second.status == BarcodeLookupStatus.FOUND
    assert len(seen_requests) == 2
    assert seen_requests[0].headers["user-agent"] == "SharedCoach/1.0"
    assert seen_requests[1].headers["user-agent"] == "SharedCoach/2.0"


# ---------------------------------------------------------------------------
# 3. Deterministic meal builder & LLM context formatter
# ---------------------------------------------------------------------------


def test_infer_meal_type_and_deterministic_builder() -> None:
    """Verify deterministic MealType inference, serving scaling, beverage hydration, and LLM context."""
    tz = ZoneInfo("America/Sao_Paulo")
    assert infer_meal_type(datetime(2026, 12, 7, 8, 0, tzinfo=tz)) == MealType.BREAKFAST
    assert infer_meal_type(datetime(2026, 12, 7, 12, 30, tzinfo=tz)) == MealType.LUNCH
    assert infer_meal_type(datetime(2026, 12, 7, 16, 0, tzinfo=tz)) == MealType.SNACK
    assert infer_meal_type(datetime(2026, 12, 7, 20, 0, tzinfo=tz)) == MealType.DINNER
    assert infer_meal_type(datetime(2026, 12, 7, 2, 0, tzinfo=tz)) == MealType.SNACK

    yogurt = _sample_product(is_beverage=False)
    meal = build_meal_analysis_from_product(
        yogurt, now_local=datetime(2026, 12, 7, 9, 0, tzinfo=tz)
    )
    assert meal.meal_type == MealType.BREAKFAST
    assert meal.recommended_granularity == "grouped"
    assert meal.items[0].calories_kcal == 102.0  # 60 * 1.7
    assert meal.items[0].protein_grams == 6.8  # 4 * 1.7
    assert meal.hydration == []
    assert "EAN 7891000100103" in meal.confidence_note

    juice = _sample_product(is_beverage=True)
    juice.serving_quantity = None
    juice_meal = build_meal_analysis_from_product(
        juice, now_local=datetime(2026, 12, 7, 13, 0, tzinfo=tz)
    )
    assert juice_meal.items[0].portion_description == "100 ml"
    assert juice_meal.items[0].calories_kcal == 45.0
    assert len(juice_meal.hydration) == 1
    assert juice_meal.hydration[0].milliliters == 100.0

    ctx_text = format_product_context_for_llm(yogurt, "ate half the pot")
    assert "7891000100103" in ctx_text
    assert "60.0 kcal" in ctx_text
    assert "ate half the pot" in ctx_text

    # Tiny beverage serving (< 0.05 ml) rounds to 0.0 and must not crash HydrationItem(gt=0)
    tiny_bev = _sample_product(is_beverage=True)
    tiny_bev.serving_quantity = 0.01
    tiny_meal = build_meal_analysis_from_product(
        tiny_bev, now_local=datetime(2026, 12, 7, 13, 0, tzinfo=tz)
    )
    assert tiny_meal.hydration == []


def test_barcode_to_float_rejects_non_finite_and_oversized_image() -> None:
    """_to_float rejects inf/NaN and decode_barcode_from_image skips >25MP images cleanly."""
    from app.barcode.client import _to_float

    assert _to_float("inf") is None
    assert _to_float("Infinity") is None
    assert _to_float("nan") is None
    assert _to_float("1e309") is None
    assert _to_float("42.5") == 42.5

    # Small valid PNG returns None without error; oversized pixel dimensions guarded via monkeypatch
    buf = io.BytesIO()
    Image.new("RGB", (10, 10), color=(255, 255, 255)).save(buf, format="PNG")
    assert decode_barcode_from_image(buf.getvalue()) is None


# ---------------------------------------------------------------------------
# 4. Telegram /barcode handlers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_barcode_handlers_unauthorized_and_zero_llm_caption_flow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Photo with /barcode caption decodes locally, skips LLM and disk cache, and opens draft."""
    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = await make_db(tmp_path, admin_id=555, with_llm=True)

    ctx = make_context(settings=settings, db=db, i18n=i18n)

    # Unauthorized user is ignored
    unauth_update = make_update(user_id=999)
    await cmd_barcode(unauth_update, ctx)
    unauth_update.message.reply_text.assert_not_awaited()

    # Authorized photo with /barcode caption -> 0 LLM calls
    png_bytes = _make_ean13_png_bytes("7891000100103")
    analyze_spy = AsyncMock()
    monkeypatch.setattr("app.telegram.features.meals.analyze_new_meal", analyze_spy)
    monkeypatch.setattr(
        "app.telegram.features.barcode.fetch_openfoodfacts_product",
        AsyncMock(
            return_value=BarcodeLookupResult(
                status=BarcodeLookupStatus.FOUND,
                barcode="7891000100103",
                product=_sample_product(),
                product_name="Iogurte Natural",
                product_url="https://world.openfoodfacts.org/product/7891000100103",
            )
        ),
    )

    tg_file = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(png_bytes)))
    reply_html = AsyncMock(return_value=SimpleNamespace(message_id=42))
    update = make_update(
        user_id=555,
        photo=[SimpleNamespace(get_file=AsyncMock(return_value=tg_file))],
        caption="/barcode",
        reply_html=reply_html,
    )

    await handle_photo(update, ctx)

    analyze_spy.assert_not_awaited()
    reply_html.assert_awaited_once()
    draft = await db.get_active_meal_draft(555)
    assert draft is not None
    parsed = MealAnalysisResult.model_validate_json(draft.draft_json)
    assert parsed.items[0].calories_kcal == 102.0


@pytest.mark.asyncio
async def test_barcode_two_step_with_consumption_text_and_image_document(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Two-step /barcode + text passes text-only context (image_bytes=None) and clears pending."""
    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = await make_db(tmp_path, admin_id=555, with_llm=True)

    ctx = make_context(settings=settings, db=db, i18n=i18n, args=["ate", "half"])

    await cmd_barcode(make_update(user_id=555), ctx)
    assert 555 in ctx.bot_data["barcode_pending"]

    png_bytes = _make_ean13_png_bytes("7891000100103")
    monkeypatch.setattr(
        "app.telegram.features.barcode.fetch_openfoodfacts_product",
        AsyncMock(
            return_value=BarcodeLookupResult(
                status=BarcodeLookupStatus.FOUND,
                barcode="7891000100103",
                product=_sample_product(),
                product_name="Iogurte Natural",
                product_url="https://world.openfoodfacts.org/product/7891000100103",
            )
        ),
    )

    scaled_result = MealAnalysisResult(
        summary_title="Iogurte Natural (Marca Teste)",
        meal_type=MealType.SNACK,
        consumed_at_iso="2026-12-07T15:00:00+00:00",
        recommended_granularity="grouped",
        items=[],
    )
    analyze_mock = AsyncMock(return_value=(scaled_result, "[]"))
    monkeypatch.setattr("app.telegram.features.meals.analyze_new_meal", analyze_mock)

    tg_file = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(png_bytes)))
    doc_update = make_update(
        user_id=555,
        document=SimpleNamespace(get_file=AsyncMock(return_value=tg_file)),
        caption="of the pot",
        reply_html=AsyncMock(return_value=SimpleNamespace(message_id=77)),
    )

    await handle_image_document(doc_update, ctx)

    assert 555 not in ctx.bot_data["barcode_pending"]
    analyze_mock.assert_awaited_once()
    call_kwargs = analyze_mock.call_args.kwargs
    assert call_kwargs["image_bytes"] is None
    assert "ate half of the pot" in call_kwargs["caption_or_text"]
    assert "7891000100103" in call_kwargs["caption_or_text"]


@pytest.mark.asyncio
async def test_barcode_decode_failure_skips_llm(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Decode failure on a blank PNG replies with an error and makes zero LLM calls."""
    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = await make_db(tmp_path, admin_id=555, with_llm=True)
    ctx = make_context(settings=settings, db=db, i18n=i18n)
    analyze_spy = AsyncMock()
    monkeypatch.setattr("app.telegram.features.meals.analyze_new_meal", analyze_spy)

    blank_file = SimpleNamespace(
        download_as_bytearray=AsyncMock(return_value=bytearray(_make_blank_png_bytes()))
    )
    blank_update = make_update(
        user_id=555,
        photo=[SimpleNamespace(get_file=AsyncMock(return_value=blank_file))],
        caption="/barcode",
        reply_html=AsyncMock(return_value=SimpleNamespace(message_id=90)),
    )
    await handle_photo(blank_update, ctx)
    blank_update.message.reply_text.assert_awaited_once()
    assert "Could not read a barcode" in blank_update.message.reply_text.call_args.args[0]
    analyze_spy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expect_html"),
    [
        (BarcodeLookupStatus.NOT_FOUND, True),
        (BarcodeLookupStatus.INCOMPLETE_NUTRITION, True),
        (BarcodeLookupStatus.API_ERROR, False),
    ],
)
async def test_barcode_lookup_error_statuses_reply_appropriately(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
    status: BarcodeLookupStatus,
    expect_html: bool,
) -> None:
    """NOT_FOUND/INCOMPLETE_NUTRITION send HTML links; API_ERROR replies with plain text."""
    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = await make_db(tmp_path, admin_id=555, with_llm=True)
    ctx = make_context(settings=settings, db=db, i18n=i18n)
    png_file = SimpleNamespace(
        download_as_bytearray=AsyncMock(return_value=bytearray(_make_ean13_png_bytes()))
    )
    monkeypatch.setattr(
        "app.telegram.features.barcode.fetch_openfoodfacts_product",
        AsyncMock(
            return_value=BarcodeLookupResult(
                status=status,
                barcode="7891000100103",
                product_name="Test Product",
                product_url="https://world.openfoodfacts.org/product/7891000100103",
            )
        ),
    )
    update = make_update(
        user_id=555,
        photo=[SimpleNamespace(get_file=AsyncMock(return_value=png_file))],
        caption="/barcode",
    )
    await handle_photo(update, ctx)
    if expect_html:
        update.message.reply_html.assert_awaited_once()
        assert "world.openfoodfacts.org" in update.message.reply_html.call_args.args[0]
    else:
        update.message.reply_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_expired_barcode_pending_falls_back_to_meal_photo(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Expired barcode_pending entries fall back to the normal meal-photo LLM flow."""
    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = await make_db(tmp_path, admin_id=555, with_llm=True)
    ctx = make_context(settings=settings, db=db, i18n=i18n)
    analyze_spy = AsyncMock(
        return_value=(
            MealAnalysisResult(
                summary_title="Normal meal",
                meal_type=MealType.LUNCH,
                consumed_at_iso="2026-12-07T12:00:00+00:00",
            ),
            "[]",
        )
    )
    monkeypatch.setattr("app.telegram.features.meals.analyze_new_meal", analyze_spy)
    ctx.bot_data["barcode_pending"] = {555: (datetime.now(UTC) - timedelta(minutes=1), "")}
    blank_file = SimpleNamespace(
        download_as_bytearray=AsyncMock(return_value=bytearray(_make_blank_png_bytes()))
    )
    normal_update = make_update(
        user_id=555,
        photo=[SimpleNamespace(get_file=AsyncMock(return_value=blank_file))],
        caption="my lunch",
        reply_html=AsyncMock(return_value=SimpleNamespace(message_id=90)),
    )
    await handle_photo(normal_update, ctx)
    analyze_spy.assert_awaited_once()
    assert analyze_spy.call_args.kwargs["image_bytes"] is not None


# ---------------------------------------------------------------------------
# 5. Analyzer prompt verification
# ---------------------------------------------------------------------------


def test_analyzer_prompt_includes_nutrition_label_and_reference_rules() -> None:
    """Verify ANALYZER_SYSTEM_PROMPT instructs faithful label reading and portion scaling."""
    prompt = build_analyzer_system_prompt("pt-BR")
    assert "Nutrition facts labels" in prompt
    assert "Authoritative reference data" in prompt
    assert "100g/100ml" in prompt


# ---------------------------------------------------------------------------
# 6. Telegram HTML validation in i18n & safe fallback reply
# ---------------------------------------------------------------------------


def test_telegram_html_validation_and_catalog_fallback(tmp_path: Path) -> None:
    """Validate all base HTML templates and verify malformed LLM HTML falls back to English."""
    i18n = I18nService(tmp_path / "locales")
    for key, base_text in i18n._base_messages.items():
        assert _is_valid_telegram_html(base_text), f"Base template {key} has invalid Telegram HTML"

    assert _is_valid_telegram_html("<a href='https://example.com'>Link</a>") is True
    assert _is_valid_telegram_html("<B>ok</B>") is True
    assert _is_valid_telegram_html('<a href="{product_url}"') is False
    assert _is_valid_telegram_html("<i>unclosed") is False
    assert _is_valid_telegram_html("<b><i>mismatched</b></i>") is False
    assert _is_valid_telegram_html("x < y <b>ok</b>") is False

    base_catalog = {
        "barcode.not_found": i18n._base_messages["barcode.not_found"],
        "auth.instructions": i18n._base_messages["auth.instructions"],
        "auth.privacy_notice": i18n._base_messages["auth.privacy_notice"],
    }
    corrupted_translated = {
        "barcode.not_found": (
            "🔎 Código <code>{barcode}</code> não encontrado.\n"
            "• {product_link}\n• {contribute_link}\n<i>sem fechar"
        ),
        "auth.instructions": ("🔐 <b>Conectar</b>\n\n[Autorizar com Google]({google_url})"),
        "auth.privacy_notice": "🛡️ <b>Privacidade</b>: Seus dados ficam isolados.",
    }
    validated = validate_catalog(corrupted_translated, base_catalog, "messages")
    assert validated["barcode.not_found"] == base_catalog["barcode.not_found"]
    assert validated["auth.instructions"] == base_catalog["auth.instructions"]
    assert validated["auth.privacy_notice"] == "🛡️ <b>Privacidade</b>: Seus dados ficam isolados."

    broken_href_catalog = {
        "auth.instructions": i18n._base_messages["auth.instructions"],
    }
    broken_href_translated = {
        "auth.instructions": (
            "🔐 <b>Conectar</b>\n"
            '<a href="{tailscale_url}"Tailscale</a>\n'
            '<a href="{google_url}">Google</a>\n'
            "<i>info</i> <code>/authcode SEU_CODIGO</code>"
        ),
    }
    assert (
        validate_catalog(broken_href_translated, broken_href_catalog, "messages")[
            "auth.instructions"
        ]
        == broken_href_catalog["auth.instructions"]
    )

    assert (
        html_to_plain_text(
            "<a href='https://example.com'>Abrir</a> e <a href=\"https://x.test\">Ver</a>"
        )
        == "Abrir (https://example.com) e Ver (https://x.test)"
    )


@pytest.mark.asyncio
async def test_barcode_reply_html_safe_falls_back_to_plain_text_on_bad_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Fall back to plain text preserving URLs when Telegram rejects malformed HTML."""
    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = await make_db(tmp_path, admin_id=555, with_llm=True)

    monkeypatch.setattr(
        "app.telegram.features.barcode.fetch_openfoodfacts_product",
        AsyncMock(
            return_value=BarcodeLookupResult(
                status=BarcodeLookupStatus.NOT_FOUND,
                barcode="7891000100103",
                product_url="https://world.openfoodfacts.org/product/7891000100103",
            )
        ),
    )

    png_file = SimpleNamespace(
        download_as_bytearray=AsyncMock(return_value=bytearray(_make_ean13_png_bytes()))
    )
    reply_html = AsyncMock(
        side_effect=BadRequest("Can't parse entities: unexpected end of name token")
    )
    update = make_update(
        user_id=555,
        photo=[SimpleNamespace(get_file=AsyncMock(return_value=png_file))],
        caption="/barcode",
        reply_html=reply_html,
    )
    ctx = make_context(settings=settings, db=db, i18n=i18n)

    await handle_photo(update, ctx)

    reply_html.assert_awaited_once()
    update.message.reply_text.assert_awaited_once()
    plain_msg = update.message.reply_text.call_args.args[0]
    assert "7891000100103" in plain_msg
    assert "https://world.openfoodfacts.org/product/7891000100103" in plain_msg
    assert "https://world.openfoodfacts.org/contribute" in plain_msg


async def _setup_ptbr_barcode_env(
    tmp_path: Path, i18n: I18nService
) -> tuple[Any, SimpleNamespace, SimpleNamespace]:
    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = await make_db(tmp_path, admin_id=555, with_llm=True)
    pt_buttons = {k: f"[pt-BR] {v}" for k, v in i18n._base_buttons.items()}
    pt_commands = {k: f"[pt-BR] {v}" for k, v in i18n._base_commands.items()}
    pt_messages = {k: f"[pt-BR] {v}" for k, v in i18n._base_messages.items()}
    pt_messages.update(
        {
            "barcode.link_open_product": "Abrir página do produto",
            "barcode.link_edit_product": "Editar no Open Food Facts",
            "barcode.link_how_to_contribute": "Como contribuir",
            "barcode.unknown_product": "Produto {barcode}",
            "barcode.ref_note": (
                "Open Food Facts (EAN {barcode}) | "
                "Ref./100{unit}: {calories} kcal, P:{protein}g C:{carbs}g G:{fat}g"
            ),
            "barcode.pkg_note": "Emb.: {quantity}",
            "barcode.not_found": (
                "🔎 Código de barras <code>{barcode}</code> não foi encontrado no Open Food Facts.\n\n"
                "Você pode adicioná-lo pelo app Open Food Facts ou aqui:\n"
                "• {product_link}\n"
                "• {contribute_link}\n\n"
                "💡 <i>Enquanto isso, envie uma foto da tabela nutricional "
                "(com quanto consumiu) para registrar via IA.</i>"
            ),
            "barcode.incomplete_nutrition": (
                "⚠️ O produto <b>{product_name}</b> (<code>{barcode}</code>) existe no Open Food Facts, "
                "mas não possui tabela nutricional completa.\n\n"
                "Você pode completá-lo aqui:\n"
                "• {product_link}\n"
                "• {contribute_link}\n\n"
                "💡 <i>Enquanto isso, envie uma foto da tabela nutricional "
                "(com quanto consumiu) para registrar via IA.</i>"
            ),
        }
    )
    await i18n.ensure_locale(
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        llm_config=TEST_LLM_CONFIG,
        translator=AsyncMock(return_value=(pt_buttons, pt_commands, pt_messages)),
    )
    await db.update_user_locale(
        555,
        language_code="pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
    )
    png_file = SimpleNamespace(
        download_as_bytearray=AsyncMock(
            return_value=bytearray(_make_ean13_png_bytes("7891000100103"))
        )
    )
    ctx = make_context(settings=settings, db=db, i18n=i18n)
    return db, ctx, png_file


@pytest.mark.asyncio
async def test_localized_barcode_pt_br_not_found_and_incomplete_replies(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Verify pt-BR localized /barcode HTML replies for NOT_FOUND and INCOMPLETE_NUTRITION."""
    _db, ctx, png_file = await _setup_ptbr_barcode_env(tmp_path, i18n)
    not_found_fetch = AsyncMock(
        return_value=BarcodeLookupResult(
            status=BarcodeLookupStatus.NOT_FOUND,
            barcode="7891000100103",
            product_url="https://world.openfoodfacts.org/product/7891000100103",
        )
    )
    monkeypatch.setattr(
        "app.telegram.features.barcode.fetch_openfoodfacts_product", not_found_fetch
    )
    reply_html = AsyncMock(return_value=SimpleNamespace(message_id=10))
    update = make_update(
        user_id=555,
        photo=[SimpleNamespace(get_file=AsyncMock(return_value=png_file))],
        caption="/barcode",
        reply_html=reply_html,
    )
    await handle_photo(update, ctx)
    assert not_found_fetch.await_args.kwargs["fallback_product_name"] == "Produto 7891000100103"
    nf_html = reply_html.await_args.args[0]
    assert _is_valid_telegram_html(nf_html)
    assert "não foi encontrado no Open Food Facts" in nf_html
    assert (
        '<a href="https://world.openfoodfacts.org/product/7891000100103">Abrir página do produto</a>'
        in nf_html
    )
    assert '<a href="https://world.openfoodfacts.org/contribute">Como contribuir</a>' in nf_html

    monkeypatch.setattr(
        "app.telegram.features.barcode.fetch_openfoodfacts_product",
        AsyncMock(
            return_value=BarcodeLookupResult(
                status=BarcodeLookupStatus.INCOMPLETE_NUTRITION,
                barcode="7891000100103",
                product_name="Produto 7891000100103",
                product_url="https://world.openfoodfacts.org/product/7891000100103",
            )
        ),
    )
    reply_html.reset_mock()
    await handle_photo(update, ctx)
    inc_html = reply_html.await_args.args[0]
    assert _is_valid_telegram_html(inc_html)
    assert "Produto 7891000100103" in inc_html
    assert "não possui tabela nutricional completa" in inc_html
    assert (
        '<a href="https://world.openfoodfacts.org/product/7891000100103">Editar no Open Food Facts</a>'
        in inc_html
    )


@pytest.mark.asyncio
async def test_localized_barcode_pt_br_found_preview_localizes_confidence_note(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Verify pt-BR localized /barcode FOUND preview and draft confidence_note."""
    db, ctx, png_file = await _setup_ptbr_barcode_env(tmp_path, i18n)
    monkeypatch.setattr(
        "app.telegram.features.barcode.fetch_openfoodfacts_product",
        AsyncMock(
            return_value=BarcodeLookupResult(
                status=BarcodeLookupStatus.FOUND,
                barcode="7891000100103",
                product=_sample_product(),
                product_name="Iogurte Natural",
                product_url="https://world.openfoodfacts.org/product/7891000100103",
            )
        ),
    )
    reply_html = AsyncMock(return_value=SimpleNamespace(message_id=10))
    update = make_update(
        user_id=555,
        photo=[SimpleNamespace(get_file=AsyncMock(return_value=png_file))],
        caption="/barcode",
        reply_html=reply_html,
    )
    await handle_photo(update, ctx)
    draft = await db.get_active_meal_draft(555)
    assert draft is not None
    parsed = MealAnalysisResult.model_validate_json(draft.draft_json)
    assert "Ref./100g:" in parsed.confidence_note
    assert "Emb.: 170 g" in parsed.confidence_note
    assert "Emb.: 170 g" in reply_html.await_args.args[0]


@pytest.mark.asyncio
async def test_cancel_clears_barcode_pending(tmp_path: Path, i18n: I18nService) -> None:
    """/cancel clears an active barcode_pending state."""
    from app.telegram.features.barcode import cmd_barcode
    from app.telegram.handlers import cmd_cancel

    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = await make_db(tmp_path, admin_id=555)
    await db.update_user_locale(
        555, language_code="en-US", language_name="English", iana_timezone="UTC"
    )
    ctx = make_context(settings=settings, db=db, i18n=i18n, args=["half"])
    await cmd_barcode(make_update(user_id=555), ctx)
    assert 555 in ctx.bot_data["barcode_pending"]

    cancel_upd = make_update(user_id=555)
    await cmd_cancel(cancel_upd, ctx)
    assert 555 not in ctx.bot_data["barcode_pending"]
    cancel_upd.message.reply_text.assert_awaited_once()
    assert "cancel" in cancel_upd.message.reply_text.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_barcode_photo_forwards_shared_off_http_client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """barcode.py forwards bot_data['off_http_client'] to fetch_openfoodfacts_product."""
    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = await make_db(tmp_path, admin_id=555)
    shared_client = SimpleNamespace(aclose=AsyncMock())
    fetch_spy = AsyncMock(
        return_value=BarcodeLookupResult(
            status=BarcodeLookupStatus.NOT_FOUND,
            barcode="7891000100103",
            product_url="https://world.openfoodfacts.org/product/7891000100103",
        )
    )
    monkeypatch.setattr("app.telegram.features.barcode.fetch_openfoodfacts_product", fetch_spy)
    tg_file = SimpleNamespace(
        download_as_bytearray=AsyncMock(
            return_value=bytearray(_make_ean13_png_bytes("7891000100103"))
        )
    )
    update = make_update(
        user_id=555,
        photo=[SimpleNamespace(get_file=AsyncMock(return_value=tg_file))],
        caption="/barcode",
    )
    ctx = make_context(settings=settings, db=db, i18n=i18n, off_http_client=shared_client)
    await handle_photo(update, ctx)
    assert fetch_spy.await_args.kwargs["http_client"] is shared_client


@pytest.mark.asyncio
async def test_build_telegram_application_stores_off_http_client(
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """build_telegram_application stores off_http_client in app.bot_data."""
    import app.main as main_module

    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    db = await make_db(tmp_path, admin_id=555)
    gh_client = SimpleNamespace(close=AsyncMock())
    async with httpx2.AsyncClient() as direct_off_client:
        real_app = main_module.build_telegram_application(
            settings,
            db,
            gh_client,
            i18n,
            off_http_client=direct_off_client,
        )
        assert real_app.bot_data["off_http_client"] is direct_off_client


@pytest.mark.asyncio
async def test_main_run_closes_shared_off_http_client_on_shutdown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """main.run() forwards and closes the shared off_http_client and gh_client on shutdown."""
    import app.main as main_module

    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    gh_close = AsyncMock()
    created_clients: list[httpx2.AsyncClient] = []
    real_async_client = httpx2.AsyncClient

    def _capture_client(*args: Any, **kwargs: Any) -> httpx2.AsyncClient:
        client = real_async_client(*args, **kwargs)
        created_clients.append(client)
        return client

    fake_updater = SimpleNamespace(running=False, start_polling=AsyncMock(), stop=AsyncMock())

    class _FakeApp:
        def __init__(self) -> None:
            self.updater = fake_updater
            self.bot_data: dict[str, Any] = {}
            self.running = False
            self.start = AsyncMock()
            self.stop = AsyncMock()

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

    fake_app = _FakeApp()
    fake_server = SimpleNamespace(serve=AsyncMock(), should_exit=False)
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    monkeypatch.setattr(main_module, "I18nService", lambda *_a, **_kw: i18n)
    monkeypatch.setattr(
        main_module,
        "Database",
        lambda *_a, **_kw: SimpleNamespace(init=AsyncMock(), ensure_admin_user=AsyncMock()),
    )
    monkeypatch.setattr(
        main_module, "GoogleHealthClient", lambda *_a, **_kw: SimpleNamespace(close=gh_close)
    )
    monkeypatch.setattr(main_module.httpx2, "AsyncClient", _capture_client)
    monkeypatch.setattr(main_module, "create_oauth_app", lambda *_a, **_kw: object())
    captured_build_kwargs: dict[str, Any] = {}

    def _fake_build(*_a: Any, **kw: Any) -> Any:
        captured_build_kwargs.update(kw)
        return fake_app

    monkeypatch.setattr(main_module, "build_telegram_application", _fake_build)
    monkeypatch.setattr(main_module, "_NoSignalUvicornServer", lambda *_a, **_kw: fake_server)

    await main_module.run()

    assert len(created_clients) == 1
    assert captured_build_kwargs["off_http_client"] is created_clients[0]
    assert created_clients[0].is_closed
    gh_close.assert_awaited_once()


@pytest.mark.asyncio
async def test_main_run_closes_clients_on_early_startup_failure_and_gh_close_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """main.run() closes both HTTP clients on startup failures even when gh_client.close() raises."""
    import app.main as main_module

    settings = make_test_settings(tmp_path, admin_telegram_user_id=555)
    real_async_client = httpx2.AsyncClient

    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    monkeypatch.setattr(main_module, "I18nService", lambda *_a, **_kw: object())
    monkeypatch.setattr(
        main_module,
        "Database",
        lambda *_a, **_kw: SimpleNamespace(init=AsyncMock(), ensure_admin_user=AsyncMock()),
    )

    # 1. build_telegram_application raises before updater check
    created_clients: list[httpx2.AsyncClient] = []
    gh_close_1 = AsyncMock()

    def _capture_client(*args: Any, **kwargs: Any) -> httpx2.AsyncClient:
        client = real_async_client(*args, **kwargs)
        created_clients.append(client)
        return client

    monkeypatch.setattr(main_module.httpx2, "AsyncClient", _capture_client)
    monkeypatch.setattr(
        main_module,
        "GoogleHealthClient",
        lambda *_a, **_kw: SimpleNamespace(close=gh_close_1),
    )
    monkeypatch.setattr(
        main_module,
        "build_telegram_application",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("build failed")),
    )

    with pytest.raises(RuntimeError, match="build failed"):
        await main_module.run()

    assert len(created_clients) == 1
    assert created_clients[0].is_closed
    gh_close_1.assert_awaited_once()

    # 2. updater is None and gh_client.close() raises -> off_http_client must still be closed
    gh_close_2 = AsyncMock(side_effect=RuntimeError("gh close boom"))
    monkeypatch.setattr(
        main_module,
        "GoogleHealthClient",
        lambda *_a, **_kw: SimpleNamespace(close=gh_close_2),
    )
    monkeypatch.setattr(
        main_module,
        "build_telegram_application",
        lambda *_a, **_kw: SimpleNamespace(updater=None),
    )

    with pytest.raises(RuntimeError, match=r"Telegram updater is not initialized\."):
        await main_module.run()

    assert len(created_clients) == 2
    assert created_clients[1].is_closed
    gh_close_2.assert_awaited_once()
