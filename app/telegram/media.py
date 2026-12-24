"""Legacy media cache cleanup helpers with strict path-traversal guards."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)


def cleanup_user_media_dir(media_cache_dir: Path, telegram_user_id: int) -> None:
    """Safely remove a user's isolated media cache directory."""
    if (
        isinstance(telegram_user_id, bool)
        or not isinstance(telegram_user_id, int)
        or telegram_user_id <= 0
    ):
        return
    resolved_root = media_cache_dir.resolve()
    candidate = (resolved_root / str(telegram_user_id)).resolve()
    if candidate == resolved_root or not candidate.is_relative_to(resolved_root):
        logger.warning("Refusing to remove media dir outside media_cache_dir: %s", candidate)
        return
    if candidate.exists():

        def _log_rmtree_error(_func: object, path: str, exc: BaseException) -> None:
            logger.warning("Failed to remove user media path %s: %s", path, exc)

        shutil.rmtree(candidate, onexc=_log_rmtree_error)


def cleanup_media_files(paths: list[str], media_cache_dir: Path) -> None:
    """Delete temporary media files only if they stay strictly inside media_cache_dir."""
    resolved_cache_dir = media_cache_dir.resolve()
    for raw in paths:
        try:
            raw_path = Path(raw)
            if raw_path.is_symlink():
                logger.warning("Skipping symlink during media cleanup: %s", raw)
                continue
            candidate = raw_path.resolve()
            if candidate == resolved_cache_dir or not candidate.is_relative_to(resolved_cache_dir):
                logger.warning("Skipping media cleanup outside media_cache_dir: %s", raw)
                continue
            candidate.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to remove temporary media %s: %s", raw, exc)
