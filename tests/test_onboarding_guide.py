from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.exceptions import (
    FallbackExceptionGroup,
    ModelHTTPError,
    ModelQuotaExceededError,
)

from app.ai.factory import ModelRole
from app.i18n._common import is_valid_telegram_html as _is_valid_telegram_html
from app.i18n.invite_guide import (
    INVITE_GUIDE_TEMPLATE_PATH,
    TELEGRAM_MAX_MESSAGE_LEN,
    InviteGuideService,
    RenderedInviteGuide,
    _diagnose_invite_guide,
    _extract_slash_commands,
    _extract_urls,
)
from app.i18n.service import ADMIN_COMMAND_ORDER, COMMAND_ORDER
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

    assert isinstance(rendered, RenderedInviteGuide)
    assert not rendered.is_fallback_english
    assert rendered.fallback_reason is None
    assert rendered.locale == "en-US"
    assert len(rendered.html) <= TELEGRAM_MAX_MESSAGE_LEN
    assert _is_valid_telegram_html(rendered.html)
    assert "inv_abc&amp;ref=1" in rendered.html
    assert "14 days" in rendered.html
    assert "10 days" in rendered.html

    for cmd in COMMAND_ORDER:
        if cmd != "start":
            assert f"/{cmd}" in rendered.html

    for admin_cmd in ADMIN_COMMAND_ORDER:
        assert f"/{admin_cmd}" not in rendered.html
    for forbidden in ("1/100", "max_users", "Active users", "VPN", "Tailscale"):
        assert forbidden not in rendered.html


def _make_guide_template_and_translator(tmp_path: Path):
    locales_dir = tmp_path / "locales"
    template_path = tmp_path / "invite_guide.html"
    base_html = (
        '👋 <b>Welcome!</b> <a href="{invite_url}">Open</a> '
        "Valid {invite_ttl_days}d. /llm /auth /barcode /today /summary /profile /disconnect /delete_data "
        "https://aistudio.google.com/ https://developers.google.com/health/setup "
        "Undo {undo_retention_days}d."
    )
    template_path.write_text(base_html, encoding="utf-8")
    calls = {"count": 0}

    async def _translate(
        llm_config,
        *,
        language_code: str,
        language_name: str,
        template: str,
    ) -> str:
        calls["count"] += 1
        await asyncio.sleep(0.02)
        return template.replace("Welcome!", f"[{language_code}] Bem-vindo!").replace(
            "Open", "Abrir"
        )

    return locales_dir, template_path, base_html, calls, _translate


@pytest.mark.asyncio
async def test_lazy_non_english_translation_deduplicates_concurrent_calls_and_caches(
    tmp_path: Path,
) -> None:
    locales_dir, template_path, _base_html, calls, _translate = _make_guide_template_and_translator(
        tmp_path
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

    assert calls["count"] == 1
    assert not results[0].is_fallback_english and results[0].fallback_reason is None
    assert "[pt-BR] Bem-vindo!" in results[0].html
    assert "inv_1" in results[0].html and "inv_2" in results[1].html

    cache_file = locales_dir / "pt-BR" / "invite_guide.json"
    assert cache_file.is_file()
    assert json.loads(cache_file.read_text(encoding="utf-8"))["locale"] == "pt-BR"

    restarted = InviteGuideService(locales_dir, template_path=template_path)
    assert restarted.has_cached_guide("pt-BR")
    cached_msg = await restarted.render_invite_guide(
        locale="pt-BR",
        invite_url="https://t.me/bot?start=inv_3",
        invite_ttl_days=7,
        undo_retention_days=7,
        llm_config=TEST_LLM_CONFIG,
        translator=_translate,
    )
    assert calls["count"] == 1 and not cached_msg.is_fallback_english
    assert "[pt-BR] Bem-vindo!" in cached_msg.html and "inv_3" in cached_msg.html


@pytest.mark.asyncio
async def test_lazy_non_english_translation_invalidates_cache_on_template_hash_change(
    tmp_path: Path,
) -> None:
    locales_dir, template_path, base_html, calls, _translate = _make_guide_template_and_translator(
        tmp_path
    )
    service = InviteGuideService(locales_dir, template_path=template_path)
    await service.render_invite_guide(
        locale="pt-BR",
        language_name="Português (Brasil)",
        invite_url="https://t.me/bot?start=inv_1",
        invite_ttl_days=7,
        undo_retention_days=7,
        llm_config=TEST_LLM_CONFIG,
        translator=_translate,
    )
    assert calls["count"] == 1

    template_path.write_text(base_html + "\n<b>Updated</b>", encoding="utf-8")
    updated = InviteGuideService(locales_dir, template_path=template_path)
    assert not updated.has_cached_guide("pt-BR")
    updated_msg = await updated.render_invite_guide(
        locale="pt-BR",
        invite_url="https://t.me/bot?start=inv_4",
        invite_ttl_days=7,
        undo_retention_days=7,
        llm_config=TEST_LLM_CONFIG,
        translator=_translate,
    )
    assert calls["count"] == 2
    assert not updated_msg.is_fallback_english
    assert "<b>Updated</b>" in updated_msg.html


@pytest.mark.asyncio
async def test_lazy_translation_falls_back_to_english_on_missing_key_error_or_invalid_output(
    tmp_path: Path,
) -> None:
    service = InviteGuideService(tmp_path / "locales")

    # 1. Missing BYOK key -> English fallback with explicit reason
    no_key_msg = await service.render_invite_guide(
        locale="es-ES",
        invite_url="https://t.me/bot?start=inv_a",
        invite_ttl_days=7,
        undo_retention_days=7,
        llm_config=None,
    )
    assert no_key_msg.is_fallback_english
    assert no_key_msg.fallback_reason and "/llm" in no_key_msg.fallback_reason
    assert "You're invited to Mini Health Coach!" in no_key_msg.html
    assert not service.has_cached_guide("es-ES")

    # 2. Translator raises -> English fallback with classified reason
    err_translator = AsyncMock(side_effect=RuntimeError("provider 503"))
    err_msg = await service.render_invite_guide(
        locale="fr-FR",
        invite_url="https://t.me/bot?start=inv_b",
        invite_ttl_days=7,
        undo_retention_days=7,
        llm_config=TEST_LLM_CONFIG,
        translator=err_translator,
    )
    assert err_msg.is_fallback_english
    assert err_msg.fallback_reason is not None
    assert "You're invited to Mini Health Coach!" in err_msg.html
    assert not service.has_cached_guide("fr-FR")

    # 3. Broken HTML, missing {invite_url}, or oversized > 4096 -> English fallback
    for bad_output in (
        "<b>unclosed {invite_url} {invite_ttl_days} {undo_retention_days}",
        "<b>Hola</b> {invite_ttl_days} {undo_retention_days}",
        service._base_template + ("x" * 3500),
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
        assert fallback.is_fallback_english
        assert fallback.fallback_reason and "validation" in fallback.fallback_reason
        assert "You're invited to Mini Health Coach!" in fallback.html
        assert "inv_c" in fallback.html
        assert _is_valid_telegram_html(fallback.html)
        assert len(fallback.html) <= TELEGRAM_MAX_MESSAGE_LEN
        assert not service.has_cached_guide("de-DE")


@pytest.mark.asyncio
async def test_invite_guide_path_traversal_rejected(tmp_path: Path) -> None:
    service = InviteGuideService(tmp_path / "locales")
    for unsafe in ("../../etc/passwd", "../data", "pt\x00BR", ".hidden"):
        with pytest.raises(ValueError):
            await service.get_template(unsafe, llm_config=TEST_LLM_CONFIG)
        assert not service.has_cached_guide(unsafe)


def test_extract_slash_commands_and_urls_avoid_false_positives() -> None:
    base = INVITE_GUIDE_TEMPLATE_PATH.read_text(encoding="utf-8").strip()
    cmds = _extract_slash_commands(base)

    for html_noise in ("/a", "/b", "/code", "/i", "/health", "/setup"):
        assert html_noise not in cmds
    assert {
        "/llm",
        "/auth",
        "/barcode",
        "/today",
        "/summary",
        "/profile",
        "/disconnect",
        "/delete_data",
    }.issubset(cmds)
    assert _extract_urls(base) == {
        "https://aistudio.google.com",
        "https://developers.google.com/health/setup",
    }

    # Valid Portuguese translation using <strong>/<em>, omitting <i>, and varying trailing '/'
    translated = (
        base.replace("You're invited to Mini Health Coach!", "Você foi convidado!")
        .replace("<b>", "<strong>")
        .replace("</b>", "</strong>")
        .replace("<i>", "")
        .replace("</i>", "")
        .replace("https://aistudio.google.com/", "https://aistudio.google.com")
        .replace(
            "https://developers.google.com/health/setup",
            "https://developers.google.com/health/setup/",
        )
    )
    assert _diagnose_invite_guide(translated, base) is None


@pytest.mark.asyncio
async def test_repair_retry_recovers_on_default_model_with_hint(tmp_path: Path) -> None:
    service = InviteGuideService(tmp_path / "locales")
    calls: list[tuple[ModelRole, str | None]] = []

    async def _translator(
        llm_config,
        *,
        language_code: str,
        language_name: str,
        template: str,
        repair_hint: str | None = None,
        role: ModelRole = ModelRole.FAST,
    ) -> str:
        calls.append((role, repair_hint))
        if len(calls) == 1:
            return "<b>Broken {invite_url} {invite_ttl_days} {undo_retention_days}"
        return template.replace(
            "You're invited to Mini Health Coach!",
            f"[{language_code}] Você foi convidado!",
        )

    rendered = await service.render_invite_guide(
        locale="pt-BR",
        language_name="Português (Brasil)",
        invite_url="https://t.me/bot?start=inv_ok",
        invite_ttl_days=7,
        undo_retention_days=7,
        llm_config=TEST_LLM_CONFIG,
        translator=_translator,
    )

    assert calls[0] == (ModelRole.FAST, None)
    assert calls[1][0] == ModelRole.DEFAULT
    assert calls[1][1] and "HTML" in calls[1][1]
    assert not rendered.is_fallback_english
    assert rendered.fallback_reason is None
    assert "[pt-BR] Você foi convidado!" in rendered.html
    assert service.has_cached_guide("pt-BR")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second_outcome", "expected_tokens"),
    [
        ("<b>broken {invite_url} {invite_ttl_days} {undo_retention_days}", ("validation",)),
        (ModelHTTPError(503, "gemini-3.8-flash", "overloaded"), ("validation", "503")),
    ],
)
async def test_repair_retry_failure_paths_do_not_cache(
    tmp_path: Path,
    second_outcome: str | Exception,
    expected_tokens: tuple[str, ...],
) -> None:
    service = InviteGuideService(tmp_path / "locales")

    async def _translator(
        llm_config,
        *,
        language_code: str,
        language_name: str,
        template: str,
        repair_hint: str | None = None,
        role: ModelRole = ModelRole.FAST,
    ) -> str:
        if role == ModelRole.FAST:
            return "<b>broken {invite_url} {invite_ttl_days} {undo_retention_days}"
        if isinstance(second_outcome, Exception):
            raise second_outcome
        return second_outcome

    res = await service.render_invite_guide(
        locale="es-ES",
        invite_url="https://t.me/bot?start=inv_fail",
        invite_ttl_days=7,
        undo_retention_days=7,
        llm_config=TEST_LLM_CONFIG,
        translator=_translator,
    )
    assert res.is_fallback_english
    assert res.fallback_reason is not None
    for token in expected_tokens:
        assert token in res.fallback_reason
    assert not service.has_cached_guide("es-ES")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "expected_reason_token", "expected_log_token"),
    [
        (
            FallbackExceptionGroup(
                "all failed",
                [
                    ModelHTTPError(503, "gemini-3.5-flash-lite", "overloaded"),
                    ModelHTTPError(503, "gemini-3.8-flash", "overloaded"),
                    ModelHTTPError(503, "gemini-4-hydrogen", "overloaded"),
                ],
            ),
            "gemini-3.5-flash-lite=503",
            "high_demand",
        ),
        (
            ModelHTTPError(401, "gemini-3.5-flash-lite", "API_KEY_INVALID"),
            "/llm",
            "invalid_api_key",
        ),
        (
            ModelQuotaExceededError("gemini-3.5-flash-lite", "quota"),
            "quota",
            "quota_exceeded",
        ),
    ],
)
async def test_provider_error_classification_skips_repair_and_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
    expected_reason_token: str,
    expected_log_token: str,
) -> None:
    service = InviteGuideService(tmp_path / "locales")
    translator = AsyncMock(side_effect=exc)

    with caplog.at_level(logging.WARNING, logger="app.i18n.invite_guide"):
        rendered = await service.render_invite_guide(
            locale="pt-BR",
            invite_url="https://t.me/bot?start=inv_err",
            invite_ttl_days=7,
            undo_retention_days=7,
            llm_config=TEST_LLM_CONFIG,
            translator=translator,
        )

    assert translator.await_count == 1
    assert rendered.is_fallback_english
    assert rendered.fallback_reason is not None
    assert expected_reason_token in rendered.fallback_reason.lower()
    assert TEST_LLM_CONFIG.api_key.get_secret_value() not in rendered.fallback_reason
    assert expected_log_token in caplog.text
    assert not service.has_cached_guide("pt-BR")


@pytest.mark.asyncio
async def test_render_time_overflow_sets_fallback_metadata(tmp_path: Path) -> None:
    service = InviteGuideService(tmp_path / "locales")

    async def _near_limit_translator(
        llm_config,
        *,
        language_code: str,
        language_name: str,
        template: str,
    ) -> str:
        # Passes _diagnose_invite_guide (sample URL ~90 chars) but overflows with huge invite_url
        return template.replace("You're invited to Mini Health Coach!", "Você foi convidado!") + (
            " " + ("a" * 1600)
        )

    rendered = await service.render_invite_guide(
        locale="pt-BR",
        invite_url="https://t.me/bot?start=inv_" + ("z" * 400),
        invite_ttl_days=7,
        undo_retention_days=7,
        llm_config=TEST_LLM_CONFIG,
        translator=_near_limit_translator,
    )

    assert rendered.is_fallback_english
    assert rendered.fallback_reason and "4096" in rendered.fallback_reason
    assert "You're invited to Mini Health Coach!" in rendered.html
