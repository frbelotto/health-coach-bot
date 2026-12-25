"""Layer-3 adapters turning normalized BarcodeProduct data into meal drafts and LLM context."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from app.ai.models import HydrationItem, MealAnalysisResult, MealItem
from app.barcode.client import BarcodeProduct
from app.google_health.models import MealType

if TYPE_CHECKING:
    from app.i18n.service import I18nLike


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
