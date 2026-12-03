from __future__ import annotations

import html
import logging
import uuid
from datetime import datetime
from pathlib import Path

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import ContextTypes

from app.ai.analyzer import analyze_new_meal, optimize_image_bytes, refine_meal
from app.ai.coach import CoachDeps, generate_weekly_summary_text, run_coach_chat
from app.ai.models import IntentKind, MealAnalysisResult
from app.ai.router import classify_intent
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthAPIError, GoogleHealthAuthError, GoogleHealthClient
from app.google_health.models import build_hydration_log_payload
from app.google_health.queries import get_daily_summary
from app.oauth_server import build_authorization_url, exchange_code_for_tokens
from app.telegram.callbacks import build_draft_keyboard, build_undo_keyboard
from app.telegram.formatters import format_daily_summary, format_meal_preview, format_profile

logger = logging.getLogger(__name__)


def _is_authorized(update: Update, settings: Settings) -> bool:
    user = update.effective_user
    if not user:
        return False
    if settings.allowed_telegram_user_id <= 0:
        return False
    return user.id == settings.allowed_telegram_user_id


def _get_deps(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> CoachDeps:
    return CoachDeps(
        settings=context.bot_data["settings"],
        db=context.bot_data["db"],
        gh_client=context.bot_data["gh_client"],
        telegram_user_id=user_id,
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message:
        return

    db: Database = context.bot_data["db"]
    tokens = await db.get_oauth_tokens()
    status = "✅ Conectado ao Google Health" if tokens else "⚠️ Ainda não conectado (use /auth)"

    await update.message.reply_html(
        "👋 <b>Mini Health Coach ativo!</b>\n\n"
        f"Status: {status}\n\n"
        "<b>Como usar:</b>\n"
        "• 📸 Envie a <b>foto de uma refeição</b> (com ou sem legenda) para estimar calorias e macros.\n"
        "• 🎙️ Ou mande <b>texto/áudio</b> dizendo o que comeu ou bebeu.\n"
        "• 💬 Pergunte qualquer coisa sobre sua saúde, sono, treinos ou alimentação.\n\n"
        "<b>Comandos úteis:</b>\n"
        "/hoje — Resumo instantâneo de hoje (sem gastar cota de IA)\n"
        "/agua 500 — Registrar água rapidamente (ml)\n"
        "/resumo — Análise semanal do Coach\n"
        "/perfil — Ver ou limpar seu perfil opcional\n"
        "/auth — Conectar ou renovar acesso ao Google Health"
    )


async def cmd_auth(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message:
        return

    db: Database = context.bot_data["db"]
    base = settings.public_base_url.rstrip("/")
    local_start = f"{base}/oauth/start"
    google_url = await build_authorization_url(settings, db)

    await update.message.reply_html(
        "🔐 <b>Conectar / Renovar Google Health</b>\n\n"
        f"1️⃣ Se estiver usando Tailscale Serve, toque aqui:\n<a href=\"{html.escape(local_start)}\">Autorizar via Tailscale</a>\n\n"
        f"2️⃣ Ou abra direto o link do Google:\n<a href=\"{html.escape(google_url)}\">Autorizar no Google</a>\n\n"
        "<i>Se o navegador não conseguir abrir o callback local após autorizar, "
        "copie o parâmetro <code>code=...</code> da URL e envie aqui com:</i>\n"
        "<code>/authcode SEU_CODIGO</code>",
        disable_web_page_preview=True,
    )


async def cmd_authcode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message:
        return

    if not context.args:
        await update.message.reply_text("Uso: /authcode <codigo_oauth>")
        return

    code = " ".join(context.args).strip()
    db: Database = context.bot_data["db"]
    try:
        await exchange_code_for_tokens(code=code, settings=settings, db=db)
    except Exception as exc:
        await update.message.reply_text(f"❌ Falha ao trocar código OAuth: {exc}")
        return

    await update.message.reply_text("✅ Google Health conectado com sucesso!")


async def cmd_hoje(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message:
        return

    gh_client: GoogleHealthClient = context.bot_data["gh_client"]
    await update.message.chat.send_action(ChatAction.TYPING)
    try:
        today = datetime.now(settings.tz).date()
        summary = await get_daily_summary(gh_client, target_date=today, tz=settings.tz)
    except GoogleHealthAuthError as exc:
        await update.message.reply_text(f"🔐 {exc}")
        return
    except GoogleHealthAPIError as exc:
        await update.message.reply_text(f"⚠️ Erro ao consultar Google Health: {exc.message}")
        return

    await update.message.reply_html(format_daily_summary(summary))


async def cmd_agua(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message or not update.effective_user:
        return

    ml = 300.0
    if context.args:
        try:
            ml = float(context.args[0].replace(",", "."))
        except ValueError:
            await update.message.reply_text("Uso: /agua <mililitros> (ex.: /agua 500)")
            return

    if ml <= 0 or ml > 5000:
        await update.message.reply_text("Informe um volume entre 1 e 5000 ml.")
        return

    db: Database = context.bot_data["db"]
    gh_client: GoogleHealthClient = context.bot_data["gh_client"]
    now_local = datetime.now(settings.tz)
    try:
        payload = build_hydration_log_payload(milliliters=ml, consumed_at=now_local, tz=settings.tz)
        name = await gh_client.create_hydration_log(payload)
        rec = await db.create_logged_entry(
            draft_id=None,
            telegram_user_id=update.effective_user.id,
            data_type="hydration-log",
            resource_names=[name],
            summary_text=f"Água ({ml:.0f} ml)",
        )
    except GoogleHealthAuthError as exc:
        await update.message.reply_text(f"🔐 {exc}")
        return
    except GoogleHealthAPIError as exc:
        await update.message.reply_text(f"⚠️ Erro ao registrar hidratação: {exc.message}")
        return

    await update.message.reply_html(
        f"💧 <b>Hidratação salva:</b> {ml:.0f} ml",
        reply_markup=build_undo_keyboard([rec.id]),
    )


async def cmd_resumo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message or not update.effective_user:
        return

    await update.message.chat.send_action(ChatAction.TYPING)
    deps = _get_deps(context, update.effective_user.id)
    try:
        text = await generate_weekly_summary_text(deps)
    except Exception as exc:
        logger.exception("Erro ao gerar resumo semanal")
        await update.message.reply_text(f"⚠️ Não consegui gerar o resumo agora: {exc}")
        return

    await update.message.reply_text(text)


async def cmd_perfil(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message or not update.effective_user:
        return

    db: Database = context.bot_data["db"]
    user_id = update.effective_user.id
    if context.args and context.args[0].lower() in ("limpar", "reset", "clear"):
        await db.upsert_user_profile(
            user_id,
            goal="",
            dietary_preferences="",
            restrictions="",
            notes="",
        )
        await update.message.reply_text("🧹 Perfil limpo.")
        return

    profile = await db.get_user_profile(user_id)
    await update.message.reply_html(format_profile(profile))


async def _send_new_draft_preview(
    *,
    update: Update,
    settings: Settings,
    db: Database,
    analysis: MealAnalysisResult,
    history_json: str,
    media_paths: list[str],
) -> None:
    assert update.message and update.effective_user and update.effective_chat
    granularity = analysis.recommended_granularity
    draft = await db.create_meal_draft(
        telegram_user_id=update.effective_user.id,
        chat_id=update.effective_chat.id,
        granularity_mode=granularity,
        draft_json=analysis.model_dump_json(),
        message_history_json=history_json,
        media_paths=media_paths,
        ttl_minutes=settings.draft_ttl_minutes,
    )
    preview_text = format_meal_preview(analysis, granularity_mode=granularity, tz=settings.tz)
    keyboard = build_draft_keyboard(draft.id, granularity, len(analysis.items) > 1)
    sent = await update.message.reply_html(preview_text, reply_markup=keyboard)
    await db.update_meal_draft(draft.id, preview_message_id=sent.message_id)


async def _refine_existing_draft(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    db: Database,
    draft_id: int,
    refinement_text: str | None = None,
    audio_bytes: bytes | None = None,
) -> None:
    assert update.message and update.effective_chat
    draft = await db.get_meal_draft(draft_id)
    if not draft:
        return

    current = MealAnalysisResult.model_validate_json(draft.draft_json)
    now_local = datetime.now(settings.tz)
    updated, updated_history_json = await refine_meal(
        settings,
        now_local=now_local,
        previous_history_json=draft.message_history_json,
        current_draft=current,
        refinement_text=refinement_text,
        audio_bytes=audio_bytes,
    )
    await db.update_meal_draft(
        draft.id,
        draft_json=updated.model_dump_json(),
        message_history_json=updated_history_json,
        ttl_minutes=settings.draft_ttl_minutes,
    )

    preview_text = format_meal_preview(
        updated,
        granularity_mode=draft.granularity_mode,
        tz=settings.tz,
    )
    keyboard = build_draft_keyboard(draft.id, draft.granularity_mode, len(updated.items) > 1)

    if draft.preview_message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=draft.chat_id,
                message_id=draft.preview_message_id,
                text=preview_text,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            await update.message.reply_text("✏️ Prévia atualizada acima.")
            return
        except Exception:
            pass

    sent = await update.message.reply_html(preview_text, reply_markup=keyboard)
    await db.update_meal_draft(draft.id, preview_message_id=sent.message_id)


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message or not update.message.photo:
        return

    db: Database = context.bot_data["db"]
    await update.message.chat.send_action(ChatAction.TYPING)

    photo = update.message.photo[-1]
    tg_file = await photo.get_file()
    raw_bytes = bytes(await tg_file.download_as_bytearray())
    optimized = optimize_image_bytes(raw_bytes)

    settings.media_cache_dir.mkdir(parents=True, exist_ok=True)
    temp_path = settings.media_cache_dir / f"{uuid.uuid4().hex}.jpg"
    temp_path.write_bytes(optimized)

    try:
        analysis, history_json = await analyze_new_meal(
            settings,
            now_local=datetime.now(settings.tz),
            caption_or_text=update.message.caption,
            image_bytes=optimized,
        )
    except Exception as exc:
        temp_path.unlink(missing_ok=True)
        logger.exception("Erro ao analisar foto da refeição")
        await update.message.reply_text(f"⚠️ Não consegui analisar a foto agora: {exc}")
        return

    await _send_new_draft_preview(
        update=update,
        settings=settings,
        db=db,
        analysis=analysis,
        history_json=history_json,
        media_paths=[str(temp_path)],
    )


async def handle_voice_or_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message or not update.effective_user:
        return

    voice = update.message.voice or update.message.audio
    if not voice:
        return

    db: Database = context.bot_data["db"]
    await update.message.chat.send_action(ChatAction.TYPING)

    tg_file = await voice.get_file()
    audio_bytes = bytes(await tg_file.download_as_bytearray())
    media_type = voice.mime_type or "audio/ogg"

    active_draft = await db.get_active_meal_draft(update.effective_user.id)
    if active_draft:
        try:
            await _refine_existing_draft(
                update=update,
                context=context,
                settings=settings,
                db=db,
                draft_id=active_draft.id,
                audio_bytes=audio_bytes,
            )
        except Exception as exc:
            logger.exception("Erro ao refinar rascunho via áudio")
            await update.message.reply_text(f"⚠️ Erro ao ajustar rascunho: {exc}")
        return

    try:
        route = await classify_intent(settings, audio_bytes=audio_bytes, audio_media_type=media_type)
        if route.intent == IntentKind.LOG_ENTRY:
            analysis, history_json = await analyze_new_meal(
                settings,
                now_local=datetime.now(settings.tz),
                audio_bytes=audio_bytes,
                audio_media_type=media_type,
            )
            await _send_new_draft_preview(
                update=update,
                settings=settings,
                db=db,
                analysis=analysis,
                history_json=history_json,
                media_paths=[],
            )
            return

        deps = _get_deps(context, update.effective_user.id)
        reply = await run_coach_chat(deps, audio_bytes=audio_bytes, audio_media_type=media_type)
        await update.message.reply_text(reply)
    except Exception as exc:
        logger.exception("Erro ao processar áudio")
        await update.message.reply_text(f"⚠️ Não consegui processar o áudio agora: {exc}")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.bot_data["settings"]
    if (
        not _is_authorized(update, settings)
        or not update.message
        or not update.message.text
        or not update.effective_user
    ):
        return

    text = update.message.text.strip()
    if not text:
        return

    db: Database = context.bot_data["db"]
    await update.message.chat.send_action(ChatAction.TYPING)

    active_draft = await db.get_active_meal_draft(update.effective_user.id)
    if active_draft:
        try:
            await _refine_existing_draft(
                update=update,
                context=context,
                settings=settings,
                db=db,
                draft_id=active_draft.id,
                refinement_text=text,
            )
        except Exception as exc:
            logger.exception("Erro ao refinar rascunho via texto")
            await update.message.reply_text(f"⚠️ Erro ao ajustar rascunho: {exc}")
        return

    try:
        route = await classify_intent(settings, text=text)
        if route.intent == IntentKind.LOG_ENTRY:
            analysis, history_json = await analyze_new_meal(
                settings,
                now_local=datetime.now(settings.tz),
                caption_or_text=text,
            )
            await _send_new_draft_preview(
                update=update,
                settings=settings,
                db=db,
                analysis=analysis,
                history_json=history_json,
                media_paths=[],
            )
            return

        deps = _get_deps(context, update.effective_user.id)
        reply = await run_coach_chat(deps, text=text)
        await update.message.reply_text(reply)
    except Exception as exc:
        logger.exception("Erro ao processar texto")
        await update.message.reply_text(f"⚠️ Ocorreu um erro ao responder: {exc}")
