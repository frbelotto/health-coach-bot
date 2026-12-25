"""Shared filesystem helpers with POSIX permission hardening."""

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


def restrict_path_permissions(path: Path, mode: int) -> None:
    """Restrict filesystem permissions on POSIX hosts; no-op elsewhere.

    Intent:
        Ensure sensitive SQLite databases and locale caches are not
        world-readable on shared Unix hosts.

    Constraints:
        - Logs a warning instead of aborting when ``Path.chmod`` fails.
    """
    if os.name != "posix" or not path.exists():
        return
    try:
        path.chmod(mode)
    except OSError as exc:
        logger.warning("Could not set permissions %o on %s: %s", mode, path, exc)
