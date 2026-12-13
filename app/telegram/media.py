from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)


def user_media_dir(media_cache_dir: Path, telegram_user_id: int) -> Path:
    """Return a validated per-user subdirectory inside media_cache_dir."""
    if (
        isinstance(telegram_user_id, bool)
        or not isinstance(telegram_user_id, int)
        or telegram_user_id <= 0
    ):
        raise ValueError("telegram_user_id must be a positive integer.")

    resolved_root = media_cache_dir.resolve()
    resolved_root.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(resolved_root, 0o700)
        except OSError:
            pass

    target = (resolved_root / str(telegram_user_id)).resolve()
    if target == resolved_root or not target.is_relative_to(resolved_root):
        raise ValueError("Resolved user media directory escapes media_cache_dir.")

    target.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
    return target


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
        shutil.rmtree(candidate, ignore_errors=True)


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
