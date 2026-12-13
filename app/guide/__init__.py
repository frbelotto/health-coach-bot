"""Auto-updating user onboarding guide PDF, Markdown sync, and lazy localization."""

from app.guide.markdown import render_guide_markdown
from app.guide.renderer import render_guide_pdf
from app.guide.service import (
    GUIDE_RENDER_VERSION,
    GuideArtifact,
    GuideService,
    ProviderRow,
    build_forwardable_invite_caption,
    build_guide_document,
    get_non_admin_commands,
    get_provider_rows,
    load_base_commands_catalog,
    load_base_guide_catalog,
    resolve_build_id,
)

__all__ = [
    "GUIDE_RENDER_VERSION",
    "GuideArtifact",
    "GuideService",
    "ProviderRow",
    "build_forwardable_invite_caption",
    "build_guide_document",
    "get_non_admin_commands",
    "get_provider_rows",
    "load_base_commands_catalog",
    "load_base_guide_catalog",
    "render_guide_markdown",
    "render_guide_pdf",
    "resolve_build_id",
]
