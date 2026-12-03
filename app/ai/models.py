from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from app.google_health.models import MealType


class IntentKind(StrEnum):
    LOG_ENTRY = "log_entry"
    COACH_CHAT = "coach_chat"
    PROFILE_UPDATE = "profile_update"


class IntentRoute(BaseModel):
    intent: IntentKind = Field(
        description=(
            "log_entry se o usuário estiver relatando algo que comeu/bebeu agora ou antes; "
            "profile_update se estiver definindo objetivo, preferência alimentar ou restrição pessoal; "
            "coach_chat para perguntas, análises, dúvidas de saúde, treino, sono ou conversa geral."
        )
    )
    reason: str = Field(default="", description="Breve justificativa da classificação.")


class MealItem(BaseModel):
    name: str = Field(description="Nome claro do alimento em português (ex.: 'Arroz branco cozido (150g)').")
    portion_description: str = Field(description="Porção estimada (ex.: '1 colher de servir / ~150g').")
    calories_kcal: float = Field(ge=0, description="Calorias estimadas em kcal.")
    protein_grams: float = Field(ge=0, default=0.0, description="Proteínas em gramas.")
    carbs_grams: float = Field(ge=0, default=0.0, description="Carboidratos totais em gramas.")
    fat_grams: float = Field(ge=0, default=0.0, description="Gorduras totais em gramas.")
    saturated_fat_grams: float = Field(ge=0, default=0.0, description="Gordura saturada em gramas.")
    fiber_grams: float = Field(ge=0, default=0.0, description="Fibras alimentares em gramas.")
    sugar_grams: float = Field(ge=0, default=0.0, description="Açúcares em gramas.")
    sodium_mg: float = Field(ge=0, default=0.0, description="Sódio em miligramas.")


class HydrationItem(BaseModel):
    beverage_name: str = Field(description="Bebida consumida (ex.: 'Água', 'Café preto', 'Suco de laranja').")
    milliliters: float = Field(gt=0, description="Volume estimado em mililitros.")


class MealAnalysisResult(BaseModel):
    """Resultado estruturado da análise de foto/áudio/texto de refeição ou hidratação."""

    summary_title: str = Field(
        description="Título curto da refeição (ex.: 'Prato feito com frango grelhado' ou 'Água 500 ml')."
    )
    meal_type: MealType = Field(
        default=MealType.SNACK,
        description="Categoria da refeição: BREAKFAST, LUNCH, DINNER ou SNACK.",
    )
    consumed_at_iso: str = Field(
        description=(
            "Data e hora local da refeição em ISO 8601 com offset do usuário "
            "(ex.: '2026-12-03T12:30:00-03:00'). Se não informado, usar o horário atual fornecido."
        )
    )
    recommended_granularity: str = Field(
        default="separated",
        pattern="^(separated|grouped)$",
        description=(
            "'separated' quando há múltiplos itens distintos em um prato composto; "
            "'grouped' para lanche único, fruta ou prato homogêneo."
        ),
    )
    items: list[MealItem] = Field(
        default_factory=list,
        description="Lista de alimentos sólidos/calóricos identificados.",
    )
    hydration: list[HydrationItem] = Field(
        default_factory=list,
        description="Líquidos para registrar em hydration-log (ex.: água, chá sem açúcar).",
    )
    confidence_note: str = Field(
        default="",
        description="Observação curta sobre premissas ou itens difíceis de estimar.",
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
