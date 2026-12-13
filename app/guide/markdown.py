"""Markdown documentation renderer for ``docs/USER_GUIDE.md``.

Generates clean GitHub-Flavored Markdown directly from the single English
source catalog (``app/guide/templates/guide.json``) and live code registries
so ``docs/USER_GUIDE.md`` and the generated onboarding PDFs never drift.
"""

from __future__ import annotations

from typing import Protocol


class ProviderLike(Protocol):
    """Minimal provider row protocol consumed by Markdown rendering."""

    display_name: str
    hint_markdown: str
    models_summary: str


def _escape_md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def render_guide_markdown(
    catalog: dict[str, str],
    *,
    providers: list[ProviderLike],
    commands: list[tuple[str, str]],
    invite_ttl_days: int,
    undo_retention_days: int,
) -> str:
    """Render clean ``docs/USER_GUIDE.md`` content from the guide catalog and live registries."""

    def t(key: str, **kwargs: object) -> str:
        raw = catalog[key]
        return raw.format(**kwargs) if kwargs else raw

    lines: list[str] = [
        "<!-- Generated from app/guide/templates/guide.json + live code registries. "
        "Run: uv run python -m app.guide.build --sync-markdown -->",
        f"# {t('meta.badge').title()} — {t('meta.title')}",
        "",
        t("meta.subtitle"),
        "",
        f"> **{t('notice.title')}:** {t('notice.body')}",
        "",
        "---",
        "",
        f"## {t('access.heading')}",
        "",
        f"- {t('access.invite_only', invite_ttl_days=invite_ttl_days)}",
        f"- {t('access.byok')}",
        "",
        "---",
        "",
        f"## {t('onboarding.heading')}",
        "",
        t("onboarding.intro"),
        "",
        f"### {t('onboarding.step1.badge').title()} — {t('onboarding.step1.title')}",
        "",
        t("onboarding.step1.intro"),
        "",
        f"| {t('onboarding.step1.col_provider')} | {t('onboarding.step1.col_setup')} | {t('onboarding.step1.col_models')} |",
        "| --- | --- | --- |",
    ]

    for prov in providers:
        lines.append(
            f"| **{_escape_md_cell(prov.display_name)}** "
            f"| {_escape_md_cell(prov.hint_markdown)} "
            f"| {_escape_md_cell(prov.models_summary)} |"
        )

    lines.extend(
        [
            "",
            f"1. {t('onboarding.step1.gemini_tip')}",
            f"2. {t('onboarding.step1.key_privacy')}",
            f"3. {t('onboarding.step1.customize_models')}",
            "",
            f"> **{t('onboarding.step1.capabilities_title')}:** {t('onboarding.step1.capabilities_body')}",
            "",
            f"### {t('onboarding.step2.badge').title()} — {t('onboarding.step2.title')}",
            "",
            f"1. {t('onboarding.step2.natural_language')}",
            f"2. {t('onboarding.step2.confirm')}",
            f"3. {t('onboarding.step2.auto_localize')}",
            "",
            f"### {t('onboarding.step3.badge').title()} — {t('onboarding.step3.title')}",
            "",
            f"1. {t('onboarding.step3.prereq')}",
            f"2. {t('onboarding.step3.run_auth')}",
            f"3. {t('onboarding.step3.unverified_screen')}",
            f"4. {t('onboarding.step3.close_tab')}",
            "",
            f"> **{t('onboarding.step3.not_linked_title')}:** {t('onboarding.step3.not_linked_body')}",
            "",
            "---",
            "",
            f"## {t('usage.heading')}",
            "",
            f"### {t('usage.meal_heading')}",
            "",
            t("usage.meal_intro"),
            "",
            f"- {t('usage.meal_photo')}",
            f"- {t('usage.meal_label')}",
            f"- {t('usage.meal_voice')}",
            f"- {t('usage.meal_text')}",
            "",
            t("usage.meal_preview_intro"),
            "",
            f"- {t('usage.meal_save', undo_retention_days=undo_retention_days)}",
            f"- {t('usage.meal_toggle')}",
            f"- {t('usage.meal_refine')}",
            f"- {t('usage.meal_cancel')}",
            "",
            f"### {t('usage.barcode_heading')}",
            "",
            f"1. {t('usage.barcode_step1')}",
            f"2. {t('usage.barcode_step2')}",
            "",
            f"### {t('usage.today_heading')}",
            "",
            t("usage.today_intro"),
            "",
            f"- {t('usage.today_nutrition')}",
            f"- {t('usage.today_activity')}",
            f"- {t('usage.today_sleep')}",
            f"- {t('usage.today_workouts')}",
            f"- {t('usage.today_body')}",
            "",
            f"### {t('usage.coach_heading')}",
            "",
            f"- {t('usage.coach_ask')}",
            f"- {t('usage.coach_profile')}",
            f"- {t('usage.coach_summary')}",
            "",
            "---",
            "",
            f"## {t('commands.heading')}",
            "",
            t("commands.intro"),
            "",
            f"| {t('commands.col_command')} | {t('commands.col_description')} |",
            "| --- | --- |",
        ]
    )

    for cmd, desc in commands:
        lines.append(f"| `/{_escape_md_cell(cmd)}` | {_escape_md_cell(desc)} |")

    lines.extend(
        [
            "",
            "---",
            "",
            f"## {t('account.heading')}",
            "",
            t("account.intro"),
            "",
            f"- {t('account.lang_tz')}",
            f"- {t('account.llm')}",
            f"- {t('account.weekly_summary')}",
            f"- {t('account.clear_profile')}",
            "",
            f"### {t('account.privacy_heading')}",
            "",
            t("account.privacy_intro"),
            "",
            f"- {t('account.disconnect')}",
            f"- {t('account.delete_data')}",
            "",
            "---",
            "",
            f"## {t('faq.heading')}",
            "",
            f"| {t('faq.col_issue')} | {t('faq.col_action')} |",
            "| --- | --- |",
        ]
    )

    for idx in range(1, 7):
        lines.append(
            f"| {_escape_md_cell(t(f'faq.q{idx}'))} | {_escape_md_cell(t(f'faq.a{idx}'))} |"
        )

    lines.append("")
    return "\n".join(lines)
