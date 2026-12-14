from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.i18n.invite_guide import (
    TELEGRAM_MAX_MESSAGE_LEN,
    InviteGuideService,
)
from app.i18n.service import ADMIN_COMMAND_ORDER, COMMAND_ORDER, _is_valid_telegram_html
from tests.conftest import TEST_LLM_CONFIG


@pytest.mark.asyncio
async def test_english_invite_guide_is_valid_html_escapes_url_and_leaks_no_admin_data(
    tmp_path: Path,
) -> None:
    service = InviteGuideService(tmp_path / "locales")
    rendered = await service.render_invite_guide(
        locale="en-US",
        invite_url="https://t.me/test_bot?start=inv_abc&ref=1",
        invite_ttl_days=14,
        undo_retention_days=10,
    )

    assert len(rendered) <= TELEGRAM_MAX_MESSAGE_LEN
    assert _is_valid_telegram_html(rendered)
    assert "inv_abc&amp;ref=1" in rendered
    assert "14 days" in rendered
    assert "10 days" in rendered

    for cmd in COMMAND_ORDER:
        if cmd != "start":
            assert f"/{cmd}" in rendered

    for admin_cmd in ADMIN_COMMAND_ORDER:
        assert f"/{admin_cmd}" not in rendered
    for forbidden in ("1/100", "max_users", "Active users", "VPN", "Tailscale"):
        assert forbidden not in rendered


@pytest.mark.asyncio
async def test_lazy_non_english_translation_lock_disk_cache_and_hash_invalidation(
    tmp_path: Path,
) -> None:
    locales_dir = tmp_path / "locales"
    template_path = tmp_path / "invite_guide.html"
    base_html = (
        '👋 <b>Welcome!</b> <a href="{invite_url}">Open</a> '
        "Valid {invite_ttl_days}d. /llm /auth /barcode /today /summary /profile /disconnect /delete_data "
        "https://aistudio.google.com/ https://developers.google.com/health/setup "
        "Undo {undo_retention_days}d."
    )
    template_path.write_text(base_html, encoding="utf-8")

    call_count = 0

    async def _translate(
        llm_config,
        *,
        language_code: str,
        language_name: str,
        template: str,
    ) -> str:
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.02)
        return template.replace("Welcome!", f"[{language_code}] Bem-vindo!").replace(
            "Open", "Abrir"
        )

    service = InviteGuideService(locales_dir, template_path=template_path)
    results = await asyncio.gather(
        service.render_invite_guide(
            locale="pt-BR",
            language_name="Português (Brasil)",
            invite_url="https://t.me/bot?start=inv_1",
            invite_ttl_days=7,
            undo_retention_days=7,
            llm_config=TEST_LLM_CONFIG,
            translator=_translate,
        ),
        service.render_invite_guide(
            locale="pt-BR",
            language_name="Português (Brasil)",
            invite_url="https://t.me/bot?start=inv_2",
            invite_ttl_days=7,
            undo_retention_days=7,
            llm_config=TEST_LLM_CONFIG,
            translator=_translate,
        ),
    )

    assert call_count == 1
    assert "[pt-BR] Bem-vindo!" in results[0]
    assert "inv_1" in results[0]
    assert "inv_2" in results[1]

    cache_file = locales_dir / "pt-BR" / "invite_guide.json"
    assert cache_file.is_file()
    stored = json.loads(cache_file.read_text(encoding="utf-8"))
    assert stored["locale"] == "pt-BR"

    # Fresh service instance reuses disk cache with 0 LLM calls
    service_restarted = InviteGuideService(locales_dir, template_path=template_path)
    assert service_restarted.has_cached_guide("pt-BR")
    cached_msg = await service_restarted.render_invite_guide(
        locale="pt-BR",
        invite_url="https://t.me/bot?start=inv_3",
        invite_ttl_days=7,
        undo_retention_days=7,
        llm_config=TEST_LLM_CONFIG,
        translator=_translate,
    )
    assert call_count == 1
    assert "[pt-BR] Bem-vindo!" in cached_msg
    assert "inv_3" in cached_msg

    # Editing base template invalidates source_hash and triggers 1 re-translation
    template_path.write_text(base_html + "\n<b>Updated</b>", encoding="utf-8")
    service_updated = InviteGuideService(locales_dir, template_path=template_path)
    assert not service_updated.has_cached_guide("pt-BR")
    updated_msg = await service_updated.render_invite_guide(
        locale="pt-BR",
        invite_url="https://t.me/bot?start=inv_4",
        invite_ttl_days=7,
        undo_retention_days=7,
        llm_config=TEST_LLM_CONFIG,
        translator=_translate,
    )
    assert call_count == 2
    assert "<b>Updated</b>" in updated_msg


@pytest.mark.asyncio
async def test_lazy_translation_falls_back_to_english_on_missing_key_error_or_invalid_output(
    tmp_path: Path,
) -> None:
    service = InviteGuideService(tmp_path / "locales")

    # 1. Missing BYOK key -> English fallback
    no_key_msg = await service.render_invite_guide(
        locale="es-ES",
        invite_url="https://t.me/bot?start=inv_a",
        invite_ttl_days=7,
        undo_retention_days=7,
        llm_config=None,
    )
    assert "You're invited to Mini Health Coach!" in no_key_msg
    assert not service.has_cached_guide("es-ES")

    # 2. Translator raises -> English fallback
    err_translator = AsyncMock(side_effect=RuntimeError("provider 503"))
    err_msg = await service.render_invite_guide(
        locale="fr-FR",
        invite_url="https://t.me/bot?start=inv_b",
        invite_ttl_days=7,
        undo_retention_days=7,
        llm_config=TEST_LLM_CONFIG,
        translator=err_translator,
    )
    assert "You're invited to Mini Health Coach!" in err_msg
    assert not service.has_cached_guide("fr-FR")

    # 3. Broken HTML, missing {invite_url}, or oversized > 4096 -> English fallback
    for bad_output in (
        "<b>unclosed {invite_url} {invite_ttl_days} {undo_retention_days}",
        "<b>Hola</b> {invite_ttl_days} {undo_retention_days}",
        service._base_template + ("x" * 3500),  # noqa: SLF001
    ):
        bad_translator = AsyncMock(return_value=bad_output)
        fallback = await service.render_invite_guide(
            locale="de-DE",
            invite_url="https://t.me/bot?start=inv_c",
            invite_ttl_days=7,
            undo_retention_days=7,
            llm_config=TEST_LLM_CONFIG,
            translator=bad_translator,
        )
        assert "You're invited to Mini Health Coach!" in fallback
        assert "inv_c" in fallback
        assert _is_valid_telegram_html(fallback)
        assert len(fallback) <= TELEGRAM_MAX_MESSAGE_LEN
        assert not service.has_cached_guide("de-DE")


@pytest.mark.asyncio
async def test_invite_guide_path_traversal_rejected(tmp_path: Path) -> None:
    service = InviteGuideService(tmp_path / "locales")
    for unsafe in ("../../etc/passwd", "../data", "pt\x00BR", ".hidden"):
        with pytest.raises(ValueError):
            await service.get_template(unsafe, llm_config=TEST_LLM_CONFIG)
        assert not service.has_cached_guide(unsafe)
