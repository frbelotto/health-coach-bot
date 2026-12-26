"""Barcode command handling, local image decoding, Open Food Facts lookup, and draft routing."""

import html
import re
import time
from datetime import datetime
from typing import Any

from telegram import Update
from telegram.ext import ContextTypes

from app.barcode.adapter import (
    build_meal_analysis_from_product,
    format_product_context_for_llm,
)
from app.barcode.client import BarcodeLookupStatus, fetch_openfoodfacts_product
from app.barcode.decoder import decode_barcode_async
from app.config import Settings
from app.db import Database, UserRecord
from app.i18n.service import I18nLike
from app.observability import TelemetryEventType, TelemetryStatus
from app.telegram.deps import (
    authorized_user_context,
    effective_chat_id,
    execute_ai_flow,
    get_observability_hub,
    get_user_llm_config_or_prompt,
    refresh_for_retry,
)
from app.telegram.features.meals import (
    analyze_and_send_meal_draft,
    download_media_bytes,
    send_new_draft_preview,
)
from app.telegram.messaging import reply_html_safe
from app.telegram.progress import keep_typing
from app.telegram.state import (
    BARCODE_PENDING_KEY,
    BARCODE_PENDING_TTL,
    pop_ephemeral_state,
    set_ephemeral_state,
)

_BARCODE_CAPTION_RE = re.compile(r"^/barcode(?:@\w+)?(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)


def _build_html_link(url: str, label: str) -> str:
    return f'<a href="{html.escape(url, quote=True)}">{html.escape(label)}</a>'


def extract_barcode_caption(caption: str | None) -> tuple[bool, str]:
    """Return ``(is_barcode_command, trailing_consumption_text)`` for media captions."""
    if not caption:
        return False, ""
    match = _BARCODE_CAPTION_RE.match(caption.strip())
    if not match:
        return False, caption.strip()
    return True, (match.group(1) or "").strip()


def pop_active_barcode_pending(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> str | None:
    """Pop and return pending /barcode consumption text if it has not expired."""
    pending: dict[int, Any] = context.bot_data.setdefault(BARCODE_PENDING_KEY, {})
    return pop_ephemeral_state(pending, user_id)


async def cmd_barcode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /barcode by placing the user in a short-lived awaiting-photo state."""
    if not update.message or not update.effective_user:
        return
    consumption_text = " ".join(context.args).strip() if context.args else ""
    async with authorized_user_context(update, context) as auth:
        if auth is None:
            return
        user, i18n = auth
        pending: dict[int, Any] = context.bot_data.setdefault(BARCODE_PENDING_KEY, {})
        set_ephemeral_state(
            pending, user.telegram_user_id, consumption_text, ttl=BARCODE_PENDING_TTL
        )
    await update.message.reply_text(i18n.msg("barcode.awaiting_photo"))


async def process_barcode_photo(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    db: Database,
    user: UserRecord,
    i18n: I18nLike,
    raw_bytes: bytes,
    consumption_text: str,
) -> None:
    """Decode barcode locally, query Open Food Facts, and open a meal draft or contribution hint."""
    if update.message is None:
        return
    bot = getattr(context, "bot", None)
    chat_id = effective_chat_id(update)
    hub = get_observability_hub(getattr(context, "bot_data", None))
    started = time.monotonic()
    async with keep_typing(bot, chat_id, chat=update.message.chat):
        barcode = await decode_barcode_async(raw_bytes)
        if not barcode:
            if hub is not None:
                hub.record_interaction(
                    user_id=user.telegram_user_id,
                    flow=str(TelemetryEventType.BARCODE_LOOKUP),
                    status=str(TelemetryStatus.ERROR),
                    error_kind="decode_failed",
                    user_input_excerpt="[barcode_photo]",
                )
                await hub.emit_telemetry(
                    telegram_user_id=user.telegram_user_id,
                    event_type=TelemetryEventType.BARCODE_LOOKUP,
                    status=TelemetryStatus.ERROR,
                    latency_ms=round((time.monotonic() - started) * 1000),
                    error_kind="decode_failed",
                )
            await update.message.reply_text(i18n.msg("barcode.decode_failed"))
            return
        lookup = await fetch_openfoodfacts_product(
            barcode,
            user_agent=settings.openfoodfacts_user_agent,
            language=i18n.language_code,
            fallback_product_name=i18n.msg("barcode.unknown_product", barcode=barcode),
            http_client=context.bot_data.get("off_http_client"),
        )
    latency_ms = round((time.monotonic() - started) * 1000)
    lookup_ok = lookup.status == BarcodeLookupStatus.FOUND and lookup.product is not None
    if hub is not None:
        hub.record_interaction(
            user_id=user.telegram_user_id,
            flow=str(TelemetryEventType.BARCODE_LOOKUP),
            status=str(TelemetryStatus.OK if lookup_ok else TelemetryStatus.ERROR),
            error_kind=None if lookup_ok else str(lookup.status),
            user_input_excerpt=f"barcode={barcode}",
            bot_output_excerpt=lookup.product_name or str(lookup.status),
        )
        await hub.emit_telemetry(
            telegram_user_id=user.telegram_user_id,
            event_type=TelemetryEventType.BARCODE_LOOKUP,
            status=TelemetryStatus.OK if lookup_ok else TelemetryStatus.ERROR,
            latency_ms=latency_ms,
            error_kind=None if lookup_ok else str(lookup.status),
        )
    if lookup.status == BarcodeLookupStatus.NOT_FOUND:
        await reply_html_safe(
            update.message,
            i18n.msg(
                "barcode.not_found",
                barcode=html.escape(barcode),
                product_link=_build_html_link(
                    lookup.product_url, i18n.msg("barcode.link_open_product")
                ),
                contribute_link=_build_html_link(
                    lookup.contribute_url, i18n.msg("barcode.link_how_to_contribute")
                ),
            ),
            disable_web_page_preview=True,
        )
        return

    if lookup.status == BarcodeLookupStatus.INCOMPLETE_NUTRITION:
        await reply_html_safe(
            update.message,
            i18n.msg(
                "barcode.incomplete_nutrition",
                barcode=html.escape(barcode),
                product_name=html.escape(lookup.product_name or barcode),
                product_link=_build_html_link(
                    lookup.product_url, i18n.msg("barcode.link_edit_product")
                ),
                contribute_link=_build_html_link(
                    lookup.contribute_url, i18n.msg("barcode.link_how_to_contribute")
                ),
            ),
            disable_web_page_preview=True,
        )
        return

    if lookup.status != BarcodeLookupStatus.FOUND or not lookup.product:
        await update.message.reply_text(i18n.msg("barcode.api_error"))
        return

    now_local = datetime.now(i18n.tz)
    if consumption_text.strip():
        if update.effective_user is None:
            return
        product_context = format_product_context_for_llm(lookup.product, consumption_text)
        user_id = update.effective_user.id
        llm_config = await get_user_llm_config_or_prompt(update, context, user_id, i18n)
        if llm_config is None:
            return

        async def _run_barcode_scaling(is_retry: bool) -> None:
            ref = await refresh_for_retry(
                update,
                context,
                user=user,
                i18n=i18n,
                llm_config=llm_config,
                is_retry=is_retry,
                db=db,
            )
            if ref is None:
                return
            active_user, active_i18n, active_llm = ref
            await analyze_and_send_meal_draft(
                update=update,
                context=context,
                settings=settings,
                db=db,
                active_user=active_user,
                active_i18n=active_i18n,
                active_llm=active_llm,
                now_local=now_local,
                caption_or_text=product_context,
                is_retry=is_retry,
                flow_name_override=TelemetryEventType.BARCODE_SCALE,
            )

        await execute_ai_flow(
            update,
            context,
            user_i18n=i18n,
            operation=_run_barcode_scaling,
            task_label="barcode_scaling",
            error_msg_key="errors.process_text",
            log_msg=f"Error scaling barcode product {barcode} with consumption note",
        )
        return

    analysis = build_meal_analysis_from_product(lookup.product, now_local=now_local, i18n=i18n)
    await send_new_draft_preview(
        update=update,
        context=context,
        settings=settings,
        db=db,
        i18n=i18n,
        analysis=analysis,
        history_json="",
    )


async def handle_image_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle uncompressed image documents when sent for /barcode scanning."""
    settings: Settings = context.bot_data["settings"]
    if not update.message or not update.message.document or not update.effective_user:
        return
    async with authorized_user_context(update, context) as auth:
        if auth is None:
            return
        user, i18n = auth
        user_id = user.telegram_user_id
        is_barcode_cmd, caption_text = extract_barcode_caption(update.message.caption)
        pending_text = pop_active_barcode_pending(context, user_id)
        if not is_barcode_cmd and pending_text is None:
            return
        raw_bytes = await download_media_bytes(
            update=update,
            context=context,
            media_obj=update.message.document,
            i18n=i18n,
            user_id=user_id,
            error_key="errors.invalid_image",
        )
        if raw_bytes is None:
            return
        combined = " ".join(part for part in (pending_text, caption_text) if part).strip()
        await process_barcode_photo(
            update=update,
            context=context,
            settings=settings,
            db=context.bot_data["db"],
            user=user,
            i18n=i18n,
            raw_bytes=raw_bytes,
            consumption_text=combined,
        )
