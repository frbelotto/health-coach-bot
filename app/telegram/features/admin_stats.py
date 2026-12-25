"""Admin-only ``/stats`` telemetry dashboard command and inline window toggles."""

import html
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from app.config import Settings
from app.db import Database, UserRecord
from app.i18n.service import I18nLike
from app.telegram.auth import is_admin, require_admin_message
from app.telegram.deps import user_observability_context
from app.telegram.messaging import edit_query_message_safe, reply_html_safe
from app.telegram.retry import RetryQueueService


def _format_bytes(num_bytes: int) -> str:
    """Format a byte count into a compact human-readable size string."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def _format_uptime(started_at: datetime | None, *, now_utc: datetime | None = None) -> str:
    """Format process uptime from ``started_at`` into a compact duration label."""
    if started_at is None:
        return "n/a"
    elapsed = max(int(((now_utc or datetime.now(UTC)) - started_at).total_seconds()), 0)
    days, rem = divmod(elapsed, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {minutes}m"
    if hours > 0:
        return f"{hours}h {minutes}m"
    if minutes > 0:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def _compute_sqlite_disk_bytes(db_path: Path) -> int:
    """Sum disk bytes occupied by the SQLite database file and WAL/SHM sidecars."""
    total = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.is_file():
            total += candidate.stat().st_size
    return total


def _compute_dir_disk_bytes(directory: Path) -> int:
    """Sum disk bytes across all regular files inside ``directory``."""
    if not directory.is_dir():
        return 0
    return sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())


def _parse_stats_days(args: list[str] | None) -> int:
    """Parse ``/stats [7d|30d]`` arguments, defaulting cleanly to 7 days."""
    if not args:
        return 7
    token = args[0].strip().lower()
    if token in ("30", "30d"):
        return 30
    return 7


def _build_stats_keyboard(active_days: int) -> InlineKeyboardMarkup:
    """Build the inline window toggle and refresh keyboard for ``/stats``."""
    label_7 = "• 7d" if active_days == 7 else "7d"
    label_30 = "• 30d" if active_days == 30 else "30d"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(label_7, callback_data="stats:7d"),
                InlineKeyboardButton(label_30, callback_data="stats:30d"),
                InlineKeyboardButton("🔄 Refresh", callback_data=f"stats:refresh:{active_days}"),
            ]
        ]
    )


async def build_stats_html_and_keyboard(
    *,
    db: Database,
    settings: Settings,
    bot_data: dict[str, Any],
    days: int = 7,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build the HTML telemetry dashboard and inline controls for ``days``."""
    window_days = 30 if days == 30 else 7
    funnel = await db.get_onboarding_funnel()
    active = await db.get_active_user_counts()
    stats = await db.get_telemetry_window_stats(window_days)

    retry_queue: RetryQueueService | None = bot_data.get("retry_queue")
    retry_depth = retry_queue.active_count_global() if retry_queue is not None else 0
    started_at: datetime | None = bot_data.get("started_at")
    logfire_enabled = bool(bot_data.get("logfire_enabled", False))

    db_size = _format_bytes(_compute_sqlite_disk_bytes(settings.database_path))
    locales_size = _format_bytes(_compute_dir_disk_bytes(settings.i18n_locales_dir))

    lines = [
        f"📊 <b>Admin Telemetry — Last {window_days}d</b>",
        "",
        "<b>1. Onboarding Funnel</b>",
        f"• Registered: <code>{funnel.registered_users}/{settings.max_users}</code>",
        f"• /llm configured: <code>{funnel.llm_configured_users}</code>",
        f"• Google Health linked: <code>{funnel.google_health_connected_users}</code>",
        "",
        "<b>2. Active Users</b>",
        (
            f"• 24h: <code>{active.active_24h}</code> • "
            f"7d: <code>{active.active_7d}</code> • "
            f"30d: <code>{active.active_30d}</code>"
        ),
        "",
        "<b>3. Usage by Feature</b>",
    ]
    if stats.feature_counts:
        for event_type, count in stats.feature_counts.items():
            lines.append(f"• {html.escape(event_type)}: <code>{count}</code>")
    else:
        lines.append("• No events recorded yet.")

    lines.extend(["", "<b>4. Performance &amp; Reliability</b>"])
    if stats.flows:
        for flow in stats.flows:
            err_pct = (flow.error_count / flow.total_count * 100.0) if flow.total_count else 0.0
            p50 = f"{flow.p50_latency_ms}ms" if flow.p50_latency_ms is not None else "n/a"
            p95 = f"{flow.p95_latency_ms}ms" if flow.p95_latency_ms is not None else "n/a"
            lines.append(
                f"• {html.escape(flow.event_type)}: "
                f"p50 <code>{p50}</code> / p95 <code>{p95}</code> "
                f"(err <code>{err_pct:.0f}%</code>, fb <code>{flow.fallback_count}</code>)"
            )
    else:
        lines.append("• No latency data recorded yet.")
    lines.append(
        f"• Retries: queued <code>{stats.retry_queued}</code> • "
        f"recovered <code>{stats.retry_recovered}</code> • "
        f"failed <code>{stats.retry_failed}</code> • "
        f"fallbacks <code>{stats.fallback_triggers}</code>"
    )

    ai_token_lines = [
        f"• {html.escape(flow.event_type)}: "
        f"in <code>{flow.avg_input_tokens:.0f}</code> / out <code>{flow.avg_output_tokens:.0f}</code> tok"
        for flow in stats.flows
        if flow.avg_input_tokens is not None and flow.avg_output_tokens is not None
    ]
    lines.extend(["", "<b>5. AI Efficiency (Avg Tokens)</b>"])
    lines.extend(ai_token_lines or ["• No token usage recorded yet."])

    lines.extend(
        [
            "",
            "<b>6. Runtime Health</b>",
            f"• Uptime: <code>{_format_uptime(started_at)}</code>",
            f"• SQLite (db+wal+shm): <code>{db_size}</code>",
            f"• Locales cache: <code>{locales_size}</code>",
            f"• Retry queue depth: <code>{retry_depth}</code>",
            f"• Logfire: <code>{'ON' if logfire_enabled else 'OFF'}</code>",
        ]
    )
    return "\n".join(lines), _build_stats_keyboard(window_days)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: display consolidated metadata telemetry and runtime health."""
    auth = await require_admin_message(update, context)
    if auth is None or not update.message:
        return
    user, settings, db = auth
    days = _parse_stats_days(getattr(context, "args", None))
    async with user_observability_context(user.telegram_user_id, context):
        text, keyboard = await build_stats_html_and_keyboard(
            db=db,
            settings=settings,
            bot_data=context.bot_data,
            days=days,
        )
        await reply_html_safe(update.message, text, reply_markup=keyboard)


async def handle_stats_callback(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    target: str,
    active_user: UserRecord,
    settings: Settings,
    db: Database,
    i18n: I18nLike,
) -> None:
    """Handle ``stats:7d``, ``stats:30d``, and ``stats:refresh:<days>`` callbacks."""
    if not is_admin(active_user, settings):
        await edit_query_message_safe(query, text=i18n.msg("callbacks.unauthorized"))
        return
    days = 30 if target in ("30d", "refresh:30") else 7
    text, keyboard = await build_stats_html_and_keyboard(
        db=db,
        settings=settings,
        bot_data=context.bot_data,
        days=days,
    )
    await edit_query_message_safe(
        query,
        text=text,
        parse_mode="HTML",
        reply_markup=keyboard,
    )
