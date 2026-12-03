from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from pydantic_ai import Agent, BinaryContent, RunContext
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter, ModelRequest

from app.ai.factory import build_model
from app.ai.prompts import COACH_SYSTEM_PROMPT
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthAuthError, GoogleHealthClient
from app.google_health.queries import get_daily_summary, get_health_range_summary


@dataclass(slots=True)
class CoachDeps:
    settings: Settings
    db: Database
    gh_client: GoogleHealthClient
    telegram_user_id: int


def create_coach_agent(settings: Settings) -> Agent[CoachDeps, str]:
    agent: Agent[CoachDeps, str] = Agent(
        model=build_model(settings, for_coach=True),
        deps_type=CoachDeps,
        output_type=str,
        system_prompt=COACH_SYSTEM_PROMPT,
        retries=2,
    )

    @agent.tool
    async def fetch_daily_health_data(ctx: RunContext[CoachDeps], date_iso: str = "") -> str:
        """Consulta dados reais do Google Health para um dia específico (YYYY-MM-DD). Se vazio, usa hoje."""
        tz = ctx.deps.settings.tz
        target = date.fromisoformat(date_iso) if date_iso.strip() else datetime.now(tz).date()
        try:
            summary = await get_daily_summary(ctx.deps.gh_client, target_date=target, tz=tz)
        except GoogleHealthAuthError as exc:
            return f"AUTENTICAÇÃO NECESSÁRIA: {exc}"
        return summary.model_dump_json()

    @agent.tool
    async def fetch_range_health_data(ctx: RunContext[CoachDeps], days: int = 7) -> str:
        """Consulta dados reais consolidados do Google Health nos últimos N dias (1 a 30)."""
        tz = ctx.deps.settings.tz
        clamped = min(max(days, 1), 30)
        end_d = datetime.now(tz).date()
        start_d = end_d - timedelta(days=clamped - 1)
        try:
            summary = await get_health_range_summary(
                ctx.deps.gh_client,
                start_date=start_d,
                end_date=end_d,
                tz=tz,
            )
        except GoogleHealthAuthError as exc:
            return f"AUTENTICAÇÃO NECESSÁRIA: {exc}"
        return summary.model_dump_json()

    @agent.tool
    async def get_user_profile_context(ctx: RunContext[CoachDeps]) -> str:
        """Lê o perfil opcional do usuário (objetivo geral, preferências e restrições alimentares)."""
        profile = await ctx.deps.db.get_user_profile(ctx.deps.telegram_user_id)
        if not profile:
            return "Nenhum perfil pessoal configurado ainda."
        return (
            f"Objetivo: {profile.goal or 'não informado'} | "
            f"Preferências: {profile.dietary_preferences or 'não informadas'} | "
            f"Restrições: {profile.restrictions or 'nenhuma'} | "
            f"Notas: {profile.notes or '-'}"
        )

    @agent.tool
    async def update_user_profile_context(
        ctx: RunContext[CoachDeps],
        goal: str | None = None,
        dietary_preferences: str | None = None,
        restrictions: str | None = None,
        notes: str | None = None,
    ) -> str:
        """Atualiza o perfil opcional do usuário no SQLite (objetivo, preferências, restrições ou notas)."""
        updated = await ctx.deps.db.upsert_user_profile(
            ctx.deps.telegram_user_id,
            goal=goal,
            dietary_preferences=dietary_preferences,
            restrictions=restrictions,
            notes=notes,
        )
        return (
            "Perfil atualizado com sucesso: "
            f"Objetivo={updated.goal}, Preferências={updated.dietary_preferences}, "
            f"Restrições={updated.restrictions}, Notas={updated.notes}"
        )

    return agent


def _trim_history(messages: list[ModelMessage], limit: int) -> list[ModelMessage]:
    """Mantém apenas as últimas N mensagens garantindo que comece em um ModelRequest válido."""
    if len(messages) <= limit:
        return messages
    sliced = messages[-limit:]
    while sliced and not isinstance(sliced[0], ModelRequest):
        sliced = sliced[1:]
    return sliced


async def run_coach_chat(
    deps: CoachDeps,
    *,
    text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_media_type: str = "audio/ogg",
    agent: Agent[CoachDeps, str] | None = None,
) -> str:
    """Executa uma interação com o Mini Health Coach mantendo janela curta de memória no SQLite."""
    coach = agent or create_coach_agent(deps.settings)
    raw_history = await deps.db.get_coach_messages_json(deps.telegram_user_id)
    history = (
        ModelMessagesTypeAdapter.validate_json(raw_history.encode("utf-8"))
        if raw_history
        else None
    )

    now_local = datetime.now(deps.settings.tz)
    parts: list[str | BinaryContent] = [f"[Contexto temporal: {now_local.isoformat()}]"]
    if text:
        parts.append(text)
    if audio_bytes:
        parts.append(BinaryContent(data=audio_bytes, media_type=audio_media_type))

    result = await coach.run(parts, deps=deps, message_history=history)
    trimmed = _trim_history(result.all_messages(), deps.settings.coach_history_limit)
    serialized = ModelMessagesTypeAdapter.dump_json(trimmed).decode("utf-8")
    await deps.db.save_coach_messages_json(deps.telegram_user_id, serialized)
    return result.output


async def generate_weekly_summary_text(
    deps: CoachDeps,
    agent: Agent[CoachDeps, str] | None = None,
) -> str:
    """Gera o resumo semanal consolidando alimentação, hidratação, exercícios e sono."""
    coach = agent or create_coach_agent(deps.settings)
    tz = deps.settings.tz
    end_d = datetime.now(tz).date()
    start_d = end_d - timedelta(days=6)

    prompt = (
        f"Gere meu resumo semanal de saúde de {start_d.isoformat()} até {end_d.isoformat()}. "
        "Consulte os dados reais dos últimos 7 dias e meu perfil (se houver). "
        "Destaque tendências de alimentação (calorias/proteína), hidratação, exercícios/passos e sono, "
        "e dê 2 a 3 sugestões práticas e realistas para a próxima semana."
    )
    result = await coach.run(prompt, deps=deps)
    return result.output
