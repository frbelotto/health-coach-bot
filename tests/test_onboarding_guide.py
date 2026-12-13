from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.ai.providers import PROVIDER_PRESETS, AllowedProvider
from app.config import Settings
from app.guide import build as guide_build
from app.guide.renderer import (
    BulletListBlock,
    CalloutBlock,
    GuideDocument,
    HeadingBlock,
    ParagraphBlock,
    StepHeadingBlock,
    TableBlock,
    extract_core_font_pdf_text,
    render_guide_pdf,
)
from app.guide.service import (
    GuideService,
    build_forwardable_invite_caption,
    build_guide_document,
    load_base_commands_catalog,
    load_base_guide_catalog,
)
from app.i18n.service import ADMIN_COMMAND_ORDER, COMMAND_ORDER, I18nService
from tests.conftest import TEST_FERNET_KEY, TEST_LLM_CONFIG


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "_env_file": None,
        "telegram_bot_token": "123456:fake-token",
        "admin_telegram_user_id": 100,
        "token_encryption_key": TEST_FERNET_KEY,
        "database_path": tmp_path / "health_coach.db",
        "media_cache_dir": tmp_path / "media_cache",
        "i18n_locales_dir": tmp_path / "locales",
        "invite_ttl_days": 7,
        "undo_retention_days": 7,
        "max_users": 100,
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def _flatten_doc_text(doc: GuideDocument) -> str:
    parts: list[str] = [doc.title, doc.subtitle, doc.badge, doc.footer_left]
    for block in doc.blocks:
        if isinstance(block, (HeadingBlock, ParagraphBlock)):
            parts.append(block.text)
        elif isinstance(block, StepHeadingBlock):
            parts.append(block.badge)
            parts.append(block.title)
        elif isinstance(block, CalloutBlock):
            parts.append(block.title)
            parts.append(block.body)
        elif isinstance(block, BulletListBlock):
            parts.extend(block.items)
        elif isinstance(block, TableBlock):
            parts.extend(block.headers)
            for row in block.rows:
                parts.extend(row)
        else:
            parts.append(block.text)
    return "\n".join(parts)


def _mock_translate_guide(
    prefix: str = "[pt-BR]",
    *,
    break_key: str | None = None,
):
    async def _translate(
        llm_config,
        *,
        language_code: str,
        language_name: str,
        entries: dict[str, str],
        command_descriptions: dict[str, str] | None = None,
        repair_hints: dict[str, str] | None = None,
        role=None,
    ) -> tuple[dict[str, str], dict[str, str]]:
        translated_entries: dict[str, str] = {}
        for k, v in entries.items():
            if break_key == k and not repair_hints:
                translated_entries[k] = "BROKEN_NO_PLACEHOLDER"
            else:
                translated_entries[k] = f"{prefix} {v}"
        translated_cmds = (
            {k: f"{prefix} {v}" for k, v in command_descriptions.items()}
            if command_descriptions
            else {}
        )
        return translated_entries, translated_cmds

    return AsyncMock(side_effect=_translate)


def test_guide_renders_deterministically_without_admin_or_capacity_leaks(tmp_path: Path) -> None:
    settings = _make_settings(
        tmp_path,
        invite_ttl_days=14,
        undo_retention_days=10,
        max_users=42,
    )
    service = GuideService(settings.i18n_locales_dir, settings, build_id="v0.1.0 (abc1234)")

    artifact1 = service.get_or_build_english()
    artifact2 = service.get_or_build_english()

    assert artifact1.locale == "en-US"
    assert artifact1.pdf_bytes.startswith(b"%PDF-")
    assert b"%%EOF" in artifact1.pdf_bytes[-64:]
    assert len(artifact1.pdf_bytes) > 2000
    assert artifact1.pdf_bytes == artifact2.pdf_bytes
    assert artifact1.content_hash == artifact2.content_hash

    # Verify clickable URI annotations are embedded in the rendered PDF
    assert b"https://aistudio.google.com" in artifact1.pdf_bytes
    assert b"https://developers.google.com/health/setup" in artifact1.pdf_bytes

    # Exercise core-font fallback and inspect exact extracted PDF text
    doc, _ = build_guide_document(
        catalog=load_base_guide_catalog(),
        base_catalog=load_base_guide_catalog(),
        locale="en-US",
        settings=settings,
        localized_commands={cmd: load_base_commands_catalog()[cmd] for cmd in COMMAND_ORDER},
        build_id="v0.1.0 (abc1234)",
        using_dejavu_fonts=False,
    )
    core_pdf_a = render_guide_pdf(doc, force_core_fonts=True)
    core_pdf_b = render_guide_pdf(doc, force_core_fonts=True)
    assert core_pdf_a == core_pdf_b
    assert core_pdf_a.startswith(b"%PDF-")

    extracted = " ".join(extract_core_font_pdf_text(core_pdf_a).split())
    flat_doc = _flatten_doc_text(doc)

    assert "14 days" in extracted
    assert "10 days" in extracted
    assert "v0.1.0 (abc1234)" in extracted

    for cmd in COMMAND_ORDER:
        assert f"/{cmd}" in extracted
        assert f"/{cmd}" in flat_doc

    for provider in AllowedProvider:
        preset = PROVIDER_PRESETS[provider]
        assert preset.display_name in extracted
        assert preset.display_name in flat_doc

    # Must NEVER leak admin commands, active capacity, or max_users limit into user guide
    for admin_cmd in ADMIN_COMMAND_ORDER:
        assert f"/{admin_cmd}" not in extracted
        assert f"/{admin_cmd}" not in flat_doc
    for forbidden in ("1/42", "42 users", "1/100", "100 users", "Active users"):
        assert forbidden not in extracted
        assert forbidden not in flat_doc


def test_guide_disk_cache_hit_and_invalidation_on_settings_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _make_settings(tmp_path, invite_ttl_days=7)
    service = GuideService(settings.i18n_locales_dir, settings)

    first = service.get_or_build_english()
    pdf_path = settings.i18n_locales_dir / "en-US" / "onboarding_guide.pdf"
    sha_path = settings.i18n_locales_dir / "en-US" / "onboarding_guide.sha256"
    assert pdf_path.is_file()
    assert sha_path.read_text(encoding="utf-8").strip() == first.content_hash

    # Second read uses disk cache without re-rendering
    render_spy = AsyncMock()
    monkeypatch.setattr("app.guide.service.render_guide_pdf", lambda *a, **kw: render_spy())
    second = service.get_or_build_english()
    render_spy.assert_not_called()
    assert second.pdf_bytes == first.pdf_bytes

    # Changing invite_ttl_days invalidates cached hash and rebuilds
    monkeypatch.undo()
    updated_settings = _make_settings(tmp_path, invite_ttl_days=14)
    updated_service = GuideService(updated_settings.i18n_locales_dir, updated_settings)
    third = updated_service.get_or_build_english()
    assert third.content_hash != first.content_hash
    assert sha_path.read_text(encoding="utf-8").strip() == third.content_hash


@pytest.mark.asyncio
async def test_lazy_non_english_translation_lock_i18n_reuse_and_repair(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    i18n = I18nService(settings.i18n_locales_dir)

    # Pre-populate cached pt-BR commands in I18nService
    await i18n.ensure_locale(
        "pt-BR",
        language_name="Português (Brasil)",
        iana_timezone="America/Sao_Paulo",
        llm_config=TEST_LLM_CONFIG,
        translator=AsyncMock(
            return_value=(
                {k: f"[i18n] {v}" for k, v in i18n._base_buttons.items()},  # noqa: SLF001
                {k: f"[i18n] {v}" for k, v in i18n._base_commands.items()},  # noqa: SLF001
                {k: f"[i18n] {v}" for k, v in i18n._base_messages.items()},  # noqa: SLF001
            )
        ),
    )

    service = GuideService(settings.i18n_locales_dir, settings, i18n=i18n)
    translator = _mock_translate_guide("[pt-BR]")

    # Concurrent requests for the same locale share a single translation call via asyncio.Lock
    art_a, art_b = await asyncio.gather(
        service.get_or_build(
            "pt-BR",
            language_name="Português (Brasil)",
            llm_config=TEST_LLM_CONFIG,
            translator=translator,
        ),
        service.get_or_build(
            "pt-BR",
            language_name="Português (Brasil)",
            llm_config=TEST_LLM_CONFIG,
            translator=translator,
        ),
    )
    assert translator.await_count == 1
    # Cached I18nService commands were reused, so command_descriptions=None was passed
    assert translator.await_args.kwargs["command_descriptions"] is None
    assert art_a.locale == "pt-BR"
    assert art_a.pdf_bytes == art_b.pdf_bytes
    assert not art_a.is_fallback_english
    assert (settings.i18n_locales_dir / "pt-BR" / "onboarding_guide.json").is_file()
    assert (settings.i18n_locales_dir / "pt-BR" / "onboarding_guide.pdf").is_file()
    assert (settings.i18n_locales_dir / "pt-BR" / "onboarding_guide.sha256").is_file()

    # Fresh service instance reuses disk cache with 0 LLM calls
    service2 = GuideService(settings.i18n_locales_dir, settings, i18n=i18n)
    translator2 = _mock_translate_guide("[pt-BR]")
    art_c = await service2.get_or_build("pt-BR", llm_config=TEST_LLM_CONFIG, translator=translator2)
    translator2.assert_not_awaited()
    assert art_c.pdf_bytes == art_a.pdf_bytes

    # Unseen locale without cached I18nService catalog translates non-admin commands + repairs broken keys
    es_translator = _mock_translate_guide("[es-ES]", break_key="invite_caption.body")
    art_es = await service.get_or_build(
        "es-ES",
        language_name="Español",
        llm_config=TEST_LLM_CONFIG,
        translator=es_translator,
    )
    assert es_translator.await_count == 2  # initial pass + targeted repair retry
    first_call_cmds = es_translator.await_args_list[0].kwargs["command_descriptions"]
    assert set(first_call_cmds.keys()) == set(COMMAND_ORDER)
    assert ADMIN_COMMAND_ORDER[0] not in first_call_cmds
    assert art_es.locale == "es-ES"
    assert "{invite_url}" in art_es.invite_caption_templates["body"]


@pytest.mark.asyncio
async def test_lazy_translation_falls_back_to_english_on_missing_key_or_error(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    service = GuideService(settings.i18n_locales_dir, settings)

    # 1. No BYOK LLM config -> returns pre-built/built English fallback cleanly
    fallback_no_key = await service.get_or_build("pt-BR", llm_config=None)
    assert fallback_no_key.is_fallback_english is True
    assert fallback_no_key.locale == "en-US"
    assert fallback_no_key.pdf_bytes.startswith(b"%PDF-")

    # 2. Translator failure -> returns English fallback without failing invite
    failing_translator = AsyncMock(side_effect=RuntimeError("provider 503"))
    fallback_err = await service.get_or_build(
        "fr-FR",
        llm_config=TEST_LLM_CONFIG,
        translator=failing_translator,
    )
    assert fallback_err.is_fallback_english is True
    assert fallback_err.locale == "en-US"
    assert fallback_err.pdf_bytes == fallback_no_key.pdf_bytes


@pytest.mark.asyncio
async def test_guide_path_traversal_rejected(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    service = GuideService(settings.i18n_locales_dir, settings)

    for unsafe in ("../../etc/passwd", "../data", "pt\x00BR", ".hidden", ""):
        if not unsafe:
            continue
        with pytest.raises(ValueError):
            await service.get_or_build(unsafe, llm_config=TEST_LLM_CONFIG)


def test_forwardable_invite_caption_hygiene_and_escaping(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, invite_ttl_days=9, max_users=50)
    service = GuideService(settings.i18n_locales_dir, settings)
    artifact = service.get_or_build_english()

    url = "https://t.me/test_bot?start=inv_abc123&ref=x"
    caption = build_forwardable_invite_caption(
        artifact,
        invite_url=url,
        invite_ttl_days=settings.invite_ttl_days,
    )

    assert len(caption) <= 1024
    assert "inv_abc123&amp;ref=x" in caption
    assert "9 days" in caption
    assert "50" not in caption
    assert "100" not in caption
    assert "Active users" not in caption


def test_drift_detection_commands_providers_and_markdown_sync() -> None:
    base_commands = load_base_commands_catalog()
    base_guide = load_base_guide_catalog()

    # 1. COMMAND_ORDER and ADMIN_COMMAND_ORDER partition commands.json cleanly
    assert set(COMMAND_ORDER).isdisjoint(ADMIN_COMMAND_ORDER)
    assert set(COMMAND_ORDER) | set(ADMIN_COMMAND_ORDER) == set(base_commands.keys())

    # 2. Every AllowedProvider has an entry in PROVIDER_PRESETS
    assert set(AllowedProvider) == set(PROVIDER_PRESETS.keys())

    # 3. docs/USER_GUIDE.md matches rendered output from guide.json + defaults byte-for-byte
    docs_path = guide_build.DEFAULT_DOCS_USER_GUIDE
    expected_md = guide_build.render_current_user_guide_markdown()
    actual_md = docs_path.read_text(encoding="utf-8")
    assert actual_md == expected_md

    # 4. Every non-admin command and provider appears in docs/USER_GUIDE.md
    for cmd in COMMAND_ORDER:
        assert f"`/{cmd}`" in actual_md
    for admin_cmd in ADMIN_COMMAND_ORDER:
        assert f"`/{admin_cmd}`" not in actual_md
    for provider in AllowedProvider:
        preset = PROVIDER_PRESETS[provider]
        assert preset.display_name in actual_md
        assert preset.default_model in actual_md

    # 5. Zero user limit / capacity leaks in guide.json or docs/USER_GUIDE.md
    assert "max_users" not in actual_md
    assert "100" not in actual_md
    for val in base_guide.values():
        assert "max_users" not in val
        assert "100" not in val


def test_build_cli_prebuild_and_markdown_check(tmp_path: Path) -> None:
    out_dir = tmp_path / "locales"
    assert guide_build.main(["--output-dir", str(out_dir)]) == 0
    assert (out_dir / "en-US" / "onboarding_guide.pdf").is_file()
    assert (out_dir / "en-US" / "onboarding_guide.sha256").is_file()

    assert guide_build.main(["--check-markdown"]) == 0

    stale_md = tmp_path / "STALE.md"
    stale_md.write_text("# Outdated guide\n", encoding="utf-8")
    assert guide_build.main(["--check-markdown", "--markdown-path", str(stale_md)]) == 1
