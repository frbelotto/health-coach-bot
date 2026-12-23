from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.google_health.models import MealType


class IntentKind(StrEnum):
    LOG_ENTRY = "log_entry"
    COACH_CHAT = "coach_chat"
    PROFILE_UPDATE = "profile_update"


class IntentRoute(BaseModel):
    intent: IntentKind = Field(
        description=(
            "log_entry if the user is reporting something they ate or drank now or earlier; "
            "profile_update if the user is setting a personal goal, dietary preference, or restriction; "
            "coach_chat for questions, analyses, health/workout/sleep inquiries, or general conversation."
        )
    )
    reason: str = Field(default="", description="Brief justification for the classification.")


class MealItem(BaseModel):
    name: str = Field(description="Clear food item name (e.g., 'Cooked white rice (150g)').")
    portion_description: str = Field(
        description="Estimated portion (e.g., '1 serving spoon / ~150g')."
    )
    calories_kcal: float = Field(ge=0, description="Estimated calories in kcal.")
    protein_grams: float = Field(ge=0, default=0.0, description="Protein in grams.")
    carbs_grams: float = Field(ge=0, default=0.0, description="Total carbohydrates in grams.")
    fat_grams: float = Field(ge=0, default=0.0, description="Total fat in grams.")
    saturated_fat_grams: float = Field(ge=0, default=0.0, description="Saturated fat in grams.")
    fiber_grams: float = Field(ge=0, default=0.0, description="Dietary fiber in grams.")
    sugar_grams: float = Field(ge=0, default=0.0, description="Sugars in grams.")
    sodium_mg: float = Field(ge=0, default=0.0, description="Sodium in milligrams.")


class HydrationItem(BaseModel):
    beverage_name: str = Field(
        description="Consumed beverage (e.g., 'Water', 'Black coffee', 'Orange juice')."
    )
    milliliters: float = Field(gt=0, description="Estimated volume in milliliters.")


def _require_coach_tip_in_schema(schema: dict[str, Any]) -> None:
    """Ensure LLM providers see `coach_tip` as required while keeping Python default=''."""
    required = list(schema.get("required", []))
    if "coach_tip" not in required:
        required.append("coach_tip")
    schema["required"] = required


class MealAnalysisResult(BaseModel):
    """Structured result from analyzing a meal or hydration photo, audio, or text."""

    model_config = ConfigDict(json_schema_extra=_require_coach_tip_in_schema)

    summary_title: str = Field(
        description="Short meal title (e.g., 'Grilled chicken plate' or 'Water 500 ml')."
    )
    meal_type: MealType = Field(
        default=MealType.SNACK,
        description="Meal category: BREAKFAST, LUNCH, DINNER, or SNACK.",
    )
    consumed_at_iso: str = Field(
        description=(
            "Local date and time of the meal in ISO 8601 with user offset "
            "(e.g., '2026-12-03T12:30:00-03:00'). If not specified, use the provided current time."
        )
    )
    recommended_granularity: str = Field(
        default="separated",
        pattern="^(separated|grouped)$",
        description=(
            "'separated' when there are multiple distinct items in a composite dish; "
            "'grouped' for a single snack, fruit, or homogeneous dish."
        ),
    )
    items: list[MealItem] = Field(
        default_factory=list,
        description="List of identified solid/caloric food items.",
    )
    hydration: list[HydrationItem] = Field(
        default_factory=list,
        description="Liquids to log in hydration-log (e.g., water, unsweetened tea).",
    )
    confidence_note: str = Field(
        default="",
        description="Short note about assumptions or hard-to-estimate items.",
    )
    coach_tip: str = Field(
        default="",
        description=(
            "Concise 1-2 sentence practical tip in the active Coach persona's voice evaluating "
            "this meal against the user's profile/goals, active plan, and intake/history context. "
            "Empty if only plain water is logged."
        ),
    )
    life_impact_minutes: int | None = Field(
        default=None,
        description=(
            "Optional HENI-inspired net healthy-life minutes gained (positive), lost (negative), "
            "or 0 if neutral when HENI Life Impact is enabled and `items` is non-empty; null otherwise."
        ),
    )

    @property
    def total_calories_kcal(self) -> float:
        return round(sum(i.calories_kcal for i in self.items), 1)

    @property
    def total_protein_grams(self) -> float:
        return round(sum(i.protein_grams for i in self.items), 1)

    @property
    def total_carbs_grams(self) -> float:
        return round(sum(i.carbs_grams for i in self.items), 1)

    @property
    def total_fat_grams(self) -> float:
        return round(sum(i.fat_grams for i in self.items), 1)

    @property
    def total_fiber_grams(self) -> float:
        return round(sum(i.fiber_grams for i in self.items), 1)

    @property
    def total_hydration_ml(self) -> float:
        return round(sum(h.milliliters for h in self.hydration), 1)

    def parsed_consumed_at(self, fallback: datetime) -> datetime:
        try:
            return datetime.fromisoformat(self.consumed_at_iso)
        except ValueError:
            return fallback
