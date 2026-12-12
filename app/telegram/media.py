from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def cleanup_media_files(paths: list[str], media_cache_dir: Path) -> None:
    """Delete temporary media files only if they resolve inside media_cache_dir."""
    resolved_cache_dir = media_cache_dir.resolve()
    for raw in paths:
        try:
            candidate = Path(raw).resolve()
            if not candidate.is_relative_to(resolved_cache_dir):
                logger.warning("Skipping media cleanup outside media_cache_dir: %s", raw)
                continue
            candidate.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to remove temporary media %s: %s", raw, exc)
