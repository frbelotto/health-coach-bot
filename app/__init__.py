"""Mini Health Coach — Telegram + Pydantic AI + Google Health API v4."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("health-coach-bot")
except PackageNotFoundError:
    __version__ = "0.0.0-dev"
