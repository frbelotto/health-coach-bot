from __future__ import annotations

import asyncio
import io
import logging
import math
import re
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

import httpx2
import zxingcpp
from PIL import Image, ImageOps
from pydantic import BaseModel, Field

from app.ai.models import HydrationItem, MealAnalysisResult, MealItem
from app.google_health.models import MealType

if TYPE_CHECKING:
    from app.telegram.deps import I18nLike

logger = logging.getLogger(__name__)

OPENFOODFACTS_API_URL = "https://world.openfoodfacts.org/api/v2/product/{barcode}.json"
OPENFOODFACTS_PRODUCT_URL = "https://world.openfoodfacts.org/product/{barcode}"
OPENFOODFACTS_CONTRIBUTE_URL = "https://world.openfoodfacts.org/contribute"
OPENFOODFACTS_FIELDS = (
    "code,product_name,brands,quantity,"
    "serving_size,serving_quantity,nutriments,categories_tags,nutrition_data_per"
)


def _language_short_code(language: str) -> str:
    """Extract a 2-letter lowercase ISO language code from a BCP-47 tag."""
    primary = language.strip().lower().replace("_", "-").split("-")[0]
    return primary if len(primary) == 2 and primary.isalpha() else ""


def _openfoodfacts_fields_for(language: str) -> str:
    """Build Open Food Facts fields parameter including the active language name field."""
    short = _language_short_code(language)
    if short:
        return f"{OPENFOODFACTS_FIELDS},product_name_{short}"
    return OPENFOODFACTS_FIELDS


_RETAIL_FORMATS = (
    zxingcpp.BarcodeFormat.EAN13,
    zxingcpp.BarcodeFormat.EAN8,
    zxingcpp.BarcodeFormat.UPCA,
    zxingcpp.BarcodeFormat.UPCE,
)
_SERVING_QTY_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(g|gr|gramas?|grams?|ml|l)\b", re.IGNORECASE)
_MAX_BARCODE_IMAGE_PIXELS = 25_000_000
_MAX_BARCODE_DIM = 2400
_BARCODE_DECODE_CONCURRENCY = 2
_BARCODE_DECODE_TIMEOUT_SECONDS = 15.0
_BARCODE_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)


def _get_barcode_semaphore() -> asyncio.Semaphore:
    """Return a lazily initialized barcode decode semaphore scoped to the running event loop."""
    loop = asyncio.get_running_loop()
    sem = _BARCODE_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_BARCODE_DECODE_CONCURRENCY)
        _BARCODE_SEMAPHORES[loop] = sem
    return sem


class BarcodeLookupStatus(StrEnum):
    """Outcome of querying Open Food Facts for a product barcode."""

    FOUND = "found"
    NOT_FOUND = "not_found"
    INCOMPLETE_NUTRITION = "incomplete_nutrition"
    API_ERROR = "api_error"


class BarcodeProduct(BaseModel):
    """Normalized product nutrition data per 100g/100ml adapted from Open Food Facts."""

    barcode: str
    product_name: str
    brand: str = ""
    quantity_label: str = ""
    serving_size_label: str = ""
    serving_quantity: float | None = Field(default=None, gt=0)
    base_unit: str = "g"
    is_beverage: bool = False
    kcal_100: float = Field(ge=0)
    protein_100: float = Field(ge=0, default=0.0)
    carbs_100: float = Field(ge=0, default=0.0)
    fat_100: float = Field(ge=0, default=0.0)
    saturated_fat_100: float = Field(ge=0, default=0.0)
    fiber_100: float = Field(ge=0, default=0.0)
    sugar_100: float = Field(ge=0, default=0.0)
    sodium_mg_100: float = Field(ge=0, default=0.0)
    source_url: str


class BarcodeLookupResult(BaseModel):
    """Result wrapper for an Open Food Facts barcode lookup."""

    status: BarcodeLookupStatus
    barcode: str
    product: BarcodeProduct | None = None
    product_name: str = ""
    product_url: str
    contribute_url: str = OPENFOODFACTS_CONTRIBUTE_URL


def _extract_digits_from_results(results: list[zxingcpp.Result]) -> str | None:
    """Return the first valid numeric retail barcode string from zxing-cpp results."""
    for res in results:
        digits = "".join(ch for ch in (res.text or "") if ch.isdigit())
        if len(digits) in (8, 12, 13, 14):
            return digits
    return None


def decode_barcode_from_image(raw_bytes: bytes) -> str | None:
    """Decode an EAN/UPC retail barcode from raw image bytes using Pillow and zxing-cpp.

    Intent:
        Extract retail barcodes locally without LLM calls while bounding memory
        usage and pixel work on untrusted image uploads.

    Constraints:
        - Rejects images exceeding ``_MAX_BARCODE_IMAGE_PIXELS`` before decoding pixels.
        - Downscales images larger than ``_MAX_BARCODE_DIM`` before running zxing-cpp.
    """
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            if img.width * img.height > _MAX_BARCODE_IMAGE_PIXELS:
                logger.warning(
                    "Skipping barcode decode for oversized image (%dx%d pixels)",
                    img.width,
                    img.height,
                )
                return None

            transposed = ImageOps.exif_transpose(img)
            try:
                if max(transposed.size) > _MAX_BARCODE_DIM:
                    transposed.thumbnail((_MAX_BARCODE_DIM, _MAX_BARCODE_DIM))
                if transposed.mode not in ("RGB", "L"):
                    normalized = transposed.convert("RGB")
                else:
                    normalized = transposed

                try:
                    results = zxingcpp.read_barcodes(normalized, formats=_RETAIL_FORMATS)
                    code = _extract_digits_from_results(results)
                    if code:
                        return code

                    # Fallback pass with grayscale + autocontrast for dim or low-contrast photos
                    with normalized.convert("L") as gray_base:
                        with ImageOps.autocontrast(gray_base) as gray:
                            results = zxingcpp.read_barcodes(gray, formats=_RETAIL_FORMATS)
                            return _extract_digits_from_results(results)
                finally:
                    if normalized is not transposed:
                        normalized.close()
            finally:
                if transposed is not img:
                    transposed.close()
    except Image.DecompressionBombError, OSError, ValueError:
        logger.warning("Failed to decode barcode from invalid or oversized image bytes")
        return None
    except RuntimeError:
        logger.exception("Unexpected runtime error decoding barcode from image bytes")
        return None


async def decode_barcode_async(raw_bytes: bytes) -> str | None:
    """Run local barcode decoding in a bounded worker thread with a timeout."""
    async with _get_barcode_semaphore():
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(decode_barcode_from_image, raw_bytes),
                timeout=_BARCODE_DECODE_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "Local barcode decode timed out after %.1fs",
                _BARCODE_DECODE_TIMEOUT_SECONDS,
            )
            return None


def _to_float(value: Any) -> float | None:
    """Safely coerce a numeric/string field to a finite non-negative float."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(str(value).replace(",", ".").strip())
    except ValueError, TypeError:
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _first_nutriment(nutriments: dict[str, Any], *keys: str) -> float | None:
    """Return the first present non-negative float among candidate nutriment keys."""
    for key in keys:
        val = _to_float(nutriments.get(key))
        if val is not None:
            return val
    return None


def _parse_serving_quantity(raw_serving_qty: Any, serving_size_label: str) -> float | None:
    """Parse serving quantity in g/ml from numeric field or serving_size label."""
    numeric = _to_float(raw_serving_qty)
    if numeric is not None and numeric > 0:
        return numeric

    if not serving_size_label:
        return None

    match = _SERVING_QTY_RE.search(serving_size_label)
    if not match:
        return None
    val = _to_float(match.group(1))
    if val is None or val <= 0:
        return None
    unit = match.group(2).lower()
    if unit == "l":
        return val * 1000.0
    return val


def _detect_beverage_and_unit(
    categories_tags: list[str],
    serving_size_label: str,
    quantity_label: str,
    nutrition_data_per: str = "",
) -> tuple[bool, str]:
    """Infer whether the product is a beverage and whether base nutrition is per 100g or 100ml."""
    is_beverage = any("beverage" in tag or "drink" in tag for tag in categories_tags)
    per_norm = nutrition_data_per.strip().lower()
    if per_norm == "100ml":
        return is_beverage, "ml"
    if per_norm == "100g":
        return is_beverage, "g"

    combined_labels = f"{serving_size_label} {quantity_label}".lower()
    uses_ml = bool(re.search(r"\b\d+(?:[.,]\d+)?\s*(ml|l)\b", combined_labels))
    base_unit = "ml" if (is_beverage or uses_ml) else "g"
    return is_beverage, base_unit


def _select_product_name(
    raw: dict[str, Any],
    barcode: str,
    language: str,
    *,
    fallback_name: str | None = None,
) -> str:
    """Pick the most appropriate product name for the active language."""
    short = _language_short_code(language)
    default_name = str(raw.get("product_name") or "").strip()
    localized_name = str(raw.get(f"product_name_{short}") or "").strip() if short else ""
    fallback = fallback_name or f"Product {barcode}"
    if short == "en":
        return default_name or localized_name or fallback
    return localized_name or default_name or fallback


def _parse_openfoodfacts_product(
    barcode: str,
    payload: dict[str, Any],
    *,
    language: str = "en-US",
    fallback_product_name: str | None = None,
) -> BarcodeLookupResult:
    """Adapt an Open Food Facts API v2 product payload into BarcodeLookupResult."""
    product_url = OPENFOODFACTS_PRODUCT_URL.format(barcode=barcode)
    if payload.get("status") != 1 or not isinstance(payload.get("product"), dict):
        return BarcodeLookupResult(
            status=BarcodeLookupStatus.NOT_FOUND,
            barcode=barcode,
            product_url=product_url,
        )

    raw = payload["product"]
    product_name = _select_product_name(
        raw,
        barcode,
        language,
        fallback_name=fallback_product_name,
    )
    brand = str(raw.get("brands") or "").split(",")[0].strip()
    quantity_label = str(raw.get("quantity") or "").strip()
    serving_size_label = str(raw.get("serving_size") or "").strip()
    serving_quantity = _parse_serving_quantity(raw.get("serving_quantity"), serving_size_label)

    categories_raw = raw.get("categories_tags")
    categories_tags = (
        [str(t).lower() for t in categories_raw] if isinstance(categories_raw, list) else []
    )
    is_beverage, base_unit = _detect_beverage_and_unit(
        categories_tags,
        serving_size_label,
        quantity_label,
        nutrition_data_per=str(raw.get("nutrition_data_per") or ""),
    )

    nutriments = raw.get("nutriments")
    if not isinstance(nutriments, dict):
        nutriments = {}

    kcal_100 = _first_nutriment(nutriments, "energy-kcal_100g", "energy-kcal_100ml", "energy-kcal")
    if kcal_100 is None:
        kj_100 = _first_nutriment(nutriments, "energy-kj_100g", "energy-kj_100ml", "energy_100g")
        if kj_100 is not None:
            kcal_100 = round(kj_100 / 4.184, 1)

    protein_100 = _first_nutriment(nutriments, "proteins_100g", "proteins_100ml")
    carbs_100 = _first_nutriment(nutriments, "carbohydrates_100g", "carbohydrates_100ml")
    fat_100 = _first_nutriment(nutriments, "fat_100g", "fat_100ml")

    if kcal_100 is None or (protein_100 is None and carbs_100 is None and fat_100 is None):
        return BarcodeLookupResult(
            status=BarcodeLookupStatus.INCOMPLETE_NUTRITION,
            barcode=barcode,
            product_name=product_name,
            product_url=product_url,
        )

    saturated_fat_100 = (
        _first_nutriment(nutriments, "saturated-fat_100g", "saturated-fat_100ml") or 0.0
    )
    fiber_100 = _first_nutriment(nutriments, "fiber_100g", "fiber_100ml") or 0.0
    sugar_100 = _first_nutriment(nutriments, "sugars_100g", "sugars_100ml") or 0.0

    sodium_g_100 = _first_nutriment(nutriments, "sodium_100g", "sodium_100ml")
    if sodium_g_100 is not None:
        sodium_mg_100 = round(sodium_g_100 * 1000.0, 1)
    else:
        salt_g_100 = _first_nutriment(nutriments, "salt_100g", "salt_100ml")
        sodium_mg_100 = round((salt_g_100 / 2.5) * 1000.0, 1) if salt_g_100 is not None else 0.0

    product = BarcodeProduct(
        barcode=barcode,
        product_name=product_name,
        brand=brand,
        quantity_label=quantity_label,
        serving_size_label=serving_size_label,
        serving_quantity=serving_quantity,
        base_unit=base_unit,
        is_beverage=is_beverage,
        kcal_100=round(kcal_100, 1),
        protein_100=round(protein_100 or 0.0, 1),
        carbs_100=round(carbs_100 or 0.0, 1),
        fat_100=round(fat_100 or 0.0, 1),
        saturated_fat_100=round(saturated_fat_100, 1),
        fiber_100=round(fiber_100, 1),
        sugar_100=round(sugar_100, 1),
        sodium_mg_100=sodium_mg_100,
        source_url=product_url,
    )
    return BarcodeLookupResult(
        status=BarcodeLookupStatus.FOUND,
        barcode=barcode,
        product=product,
        product_name=product_name,
        product_url=product_url,
    )


async def fetch_openfoodfacts_product(
    barcode: str,
    *,
    user_agent: str,
    language: str = "en-US",
    fallback_product_name: str | None = None,
    timeout_seconds: float = 10.0,
) -> BarcodeLookupResult:
    """Fetch and normalize product nutrition facts from the Open Food Facts API v2."""
    clean_barcode = "".join(ch for ch in barcode if ch.isdigit())
    product_url = OPENFOODFACTS_PRODUCT_URL.format(barcode=clean_barcode)
    if len(clean_barcode) not in (8, 12, 13, 14):
        return BarcodeLookupResult(
            status=BarcodeLookupStatus.NOT_FOUND,
            barcode=clean_barcode or barcode,
            product_url=product_url,
        )

    api_url = OPENFOODFACTS_API_URL.format(barcode=clean_barcode)
    try:
        async with httpx2.AsyncClient(
            timeout=timeout_seconds,
            headers={"User-Agent": user_agent},
            follow_redirects=True,
            max_redirects=3,
        ) as client:
            resp = await client.get(api_url, params={"fields": _openfoodfacts_fields_for(language)})
    except httpx2.HTTPError as exc:
        logger.warning("Open Food Facts request failed for barcode %s: %s", clean_barcode, exc)
        return BarcodeLookupResult(
            status=BarcodeLookupStatus.API_ERROR,
            barcode=clean_barcode,
            product_url=product_url,
        )

    if resp.status_code == 404:
        return BarcodeLookupResult(
            status=BarcodeLookupStatus.NOT_FOUND,
            barcode=clean_barcode,
            product_url=product_url,
        )

    if resp.status_code != 200:
        logger.warning(
            "Open Food Facts HTTP %s for barcode %s",
            resp.status_code,
            clean_barcode,
        )
        return BarcodeLookupResult(
            status=BarcodeLookupStatus.API_ERROR,
            barcode=clean_barcode,
            product_url=product_url,
        )

    try:
        payload = resp.json()
    except ValueError:
        logger.warning("Invalid JSON from Open Food Facts for barcode %s", clean_barcode)
        return BarcodeLookupResult(
            status=BarcodeLookupStatus.API_ERROR,
            barcode=clean_barcode,
            product_url=product_url,
        )

    if not isinstance(payload, dict):
        logger.warning("Non-object JSON from Open Food Facts for barcode %s", clean_barcode)
        return BarcodeLookupResult(
            status=BarcodeLookupStatus.API_ERROR,
            barcode=clean_barcode,
            product_url=product_url,
        )

    return _parse_openfoodfacts_product(
        clean_barcode,
        payload,
        language=language,
        fallback_product_name=fallback_product_name,
    )


def infer_meal_type(now_local: datetime) -> MealType:
    """Deterministically infer MealType from the user's local hour."""
    hour = now_local.hour
    if 5 <= hour < 11:
        return MealType.BREAKFAST
    if 11 <= hour < 15:
        return MealType.LUNCH
    if 18 <= hour < 23:
        return MealType.DINNER
    return MealType.SNACK


def _display_name(product: BarcodeProduct) -> str:
    """Build a concise display name combining product name and brand when distinct."""
    if product.brand and product.brand.lower() not in product.product_name.lower():
        return f"{product.product_name} ({product.brand})"
    return product.product_name


def build_meal_analysis_from_product(
    product: BarcodeProduct,
    *,
    now_local: datetime,
    i18n: I18nLike | None = None,
) -> MealAnalysisResult:
    """Build a MealAnalysisResult deterministically (zero LLM) from Open Food Facts data."""
    display_name = _display_name(product)
    amount = product.serving_quantity if product.serving_quantity else 100.0
    factor = amount / 100.0
    portion_desc = (
        product.serving_size_label
        if product.serving_quantity and product.serving_size_label
        else f"{amount:.0f} {product.base_unit}"
    )

    item = MealItem(
        name=display_name,
        portion_description=portion_desc,
        calories_kcal=round(product.kcal_100 * factor, 1),
        protein_grams=round(product.protein_100 * factor, 1),
        carbs_grams=round(product.carbs_100 * factor, 1),
        fat_grams=round(product.fat_100 * factor, 1),
        saturated_fat_grams=round(product.saturated_fat_100 * factor, 1),
        fiber_grams=round(product.fiber_100 * factor, 1),
        sugar_grams=round(product.sugar_100 * factor, 1),
        sodium_mg=round(product.sodium_mg_100 * factor, 1),
    )

    hydration: list[HydrationItem] = []
    rounded_ml = round(amount, 1)
    if product.is_beverage and product.base_unit == "ml" and rounded_ml > 0:
        hydration.append(HydrationItem(beverage_name=display_name, milliliters=rounded_ml))

    if i18n is not None:
        ref_parts = [
            i18n.msg(
                "barcode.ref_note",
                barcode=product.barcode,
                unit=product.base_unit,
                calories=f"{product.kcal_100:.0f}",
                protein=f"{product.protein_100:.1f}",
                carbs=f"{product.carbs_100:.1f}",
                fat=f"{product.fat_100:.1f}",
            )
        ]
        if product.quantity_label:
            ref_parts.append(i18n.msg("barcode.pkg_note", quantity=product.quantity_label))
    else:
        ref_parts = [
            f"Open Food Facts (EAN {product.barcode})",
            (
                f"Ref/100{product.base_unit}: {product.kcal_100:.0f} kcal, "
                f"P:{product.protein_100:.1f}g C:{product.carbs_100:.1f}g F:{product.fat_100:.1f}g"
            ),
        ]
        if product.quantity_label:
            ref_parts.append(f"Pkg: {product.quantity_label}")

    return MealAnalysisResult(
        summary_title=display_name,
        meal_type=infer_meal_type(now_local),
        consumed_at_iso=now_local.isoformat(),
        recommended_granularity="grouped",
        items=[item],
        hydration=hydration,
        confidence_note=" | ".join(ref_parts),
    )


def format_product_context_for_llm(product: BarcodeProduct, consumption_text: str) -> str:
    """Format official Open Food Facts nutrition reference + user consumption note as text-only context."""
    display_name = _display_name(product)
    lines = [
        "Authoritative Open Food Facts product data (do NOT estimate macros from memory; scale strictly from these numbers):",
        f"- Product: {display_name}",
        f"- Barcode (EAN/UPC): {product.barcode}",
        f"- Package quantity: {product.quantity_label or 'unknown'}",
        (
            f"- Label serving size: {product.serving_size_label}"
            if product.serving_size_label
            else f"- Label serving quantity: {product.serving_quantity} {product.base_unit}"
            if product.serving_quantity
            else "- Label serving size: not specified"
        ),
        f"- Is beverage: {'yes' if product.is_beverage else 'no'} (base unit: {product.base_unit})",
        (
            f"- Nutrition per 100{product.base_unit}: "
            f"{product.kcal_100} kcal | protein {product.protein_100}g | "
            f"carbs {product.carbs_100}g | fat {product.fat_100}g | "
            f"saturated_fat {product.saturated_fat_100}g | fiber {product.fiber_100}g | "
            f"sugar {product.sugar_100}g | sodium {product.sodium_mg_100}mg"
        ),
        f"- User consumption note: {consumption_text.strip()}",
    ]
    return "\n".join(lines)
