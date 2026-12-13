"""Build-time onboarding guide PDF generator and Markdown documentation sync CLI."""

from __future__ import annotations

import argparse
from pathlib import Path

from app.config import Settings
from app.guide.markdown import render_guide_markdown
from app.guide.service import (
    GuideService,
    get_non_admin_commands,
    get_provider_rows,
    load_base_guide_catalog,
)

DEFAULT_DOCS_USER_GUIDE = Path(__file__).resolve().parents[2] / "docs" / "USER_GUIDE.md"


def render_current_user_guide_markdown() -> str:
    """Render ``docs/USER_GUIDE.md`` using default ``Settings`` and live registries."""
    settings = Settings(_env_file=None)
    return render_guide_markdown(
        load_base_guide_catalog(),
        providers=get_provider_rows(),
        commands=get_non_admin_commands(),
        invite_ttl_days=settings.invite_ttl_days,
        undo_retention_days=settings.undo_retention_days,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for Dockerfile PDF prebuilding and Markdown docs sync."""
    parser = argparse.ArgumentParser(
        description="Build default English onboarding guide PDF and/or sync docs/USER_GUIDE.md."
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Target locales directory to pre-build en-US/onboarding_guide.pdf.",
    )
    parser.add_argument(
        "--sync-markdown",
        action="store_true",
        help="Regenerate docs/USER_GUIDE.md from app/guide/templates/guide.json.",
    )
    parser.add_argument(
        "--check-markdown",
        action="store_true",
        help="Verify docs/USER_GUIDE.md matches the generated output (exit 1 if stale).",
    )
    parser.add_argument(
        "--markdown-path",
        type=Path,
        default=DEFAULT_DOCS_USER_GUIDE,
        help="Target Markdown path for --sync-markdown / --check-markdown.",
    )
    args = parser.parse_args(argv)

    if args.sync_markdown or args.check_markdown:
        expected_md = render_current_user_guide_markdown()
        if args.sync_markdown:
            args.markdown_path.parent.mkdir(parents=True, exist_ok=True)
            args.markdown_path.write_text(expected_md, encoding="utf-8")
            print(f"Synced {args.markdown_path}")
        if args.check_markdown:
            actual_md = (
                args.markdown_path.read_text(encoding="utf-8")
                if args.markdown_path.is_file()
                else ""
            )
            if actual_md != expected_md:
                print(
                    f"ERROR: {args.markdown_path} is out of date with app/guide/templates/guide.json. "
                    "Run: uv run python -m app.guide.build --sync-markdown"
                )
                return 1
            print(f"Verified {args.markdown_path} is up to date.")

    if args.output_dir is not None or (not args.sync_markdown and not args.check_markdown):
        target_dir = args.output_dir or (
            Path("/app/locales") if Path("/app/locales").is_dir() else Path("locales")
        )
        settings = Settings(_env_file=None)
        service = GuideService(target_dir, settings)
        artifact = service.get_or_build_english()
        if not artifact.pdf_bytes.startswith(b"%PDF-"):
            raise RuntimeError("Generated onboarding guide is not a valid PDF.")
        print(
            f"Built {artifact.locale} guide PDF ({len(artifact.pdf_bytes)} bytes, "
            f"hash={artifact.content_hash[:8]}) in {target_dir}"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
