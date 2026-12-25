"""Open Food Facts API v2 HTTP client and normalized product models."""

from __future__ import annotations

import logging
import math
import re
from enum import StrEnum
from typing import Any

import httpx2
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

OPENFOODFACTS_API_URL = "https://world.openfoodfacts.org/api/v2/product/{barcode}.json"
OPENFOODFACTS_PRODUCT_URL = "https://world.openfoodfacts.org/product/{barcode}"
OPENFOODFACTS_CONTRIBUTE_URL = "https://world.openfoodfacts.org/contribute"
OPENFOODFACTS_FIELDS = (
    "code,product_name,brands,quantity,"
    "serving_size,serving_quantity,nutriments,categories_tags,nutrition_data_per"
)

_SERVING_QTY_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(g|gr|gramas?|grams?|ml|l)\b", re.IGNORECASE)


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
    http_client: httpx2.AsyncClient | None = None,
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
    params = {"fields": _openfoodfacts_fields_for(language)}
    headers = {"User-Agent": user_agent}
    try:
        if http_client is not None:
            resp = await http_client.get(
                api_url,
                params=params,
                headers=headers,
                follow_redirects=True,
                timeout=timeout_seconds,
            )
        else:
            async with httpx2.AsyncClient(
                timeout=timeout_seconds,
                headers=headers,
                follow_redirects=True,
                max_redirects=3,
            ) as client:
                resp = await client.get(api_url, params=params)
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
