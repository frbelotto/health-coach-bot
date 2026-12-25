"""Tenant-scoped Google Health client protocol, wrapper, and domain exceptions."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

import httpx2

if TYPE_CHECKING:
    from app.google_health.client import GoogleHealthClient


class GoogleHealthAuthError(RuntimeError):
    """OAuth authentication error (missing, expired, or revoked token)."""

    def __init__(self, message: str, *, error_key: str = "session_expired") -> None:
        super().__init__(message)
        self.error_key = error_key


class GoogleHealthAccountNotLinkedError(GoogleHealthAuthError):
    """Raised when the Google account has not completed Google Health onboarding."""

    def __init__(self, message: str, *, redirect_uri: str | None = None) -> None:
        super().__init__(message, error_key="account_not_linked")
        self.redirect_uri = redirect_uri


class GoogleHealthAPIError(RuntimeError):
    """HTTP error returned by Google Health API v4."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"Google Health API HTTP {status_code}: {message}")
        self.status_code = status_code
        self.message = message


def is_account_not_linked_response(resp: httpx2.Response) -> tuple[bool, str | None]:
    """Detect Google Health 400 FAILED_PRECONDITION / ACCOUNT_NOT_LINKED."""
    try:
        payload = resp.json()
    except ValueError:
        return False, None
    if not isinstance(payload, dict):
        return False, None
    error = payload.get("error")
    if not isinstance(error, dict):
        return False, None

    details = error.get("details")
    if isinstance(details, list):
        for item in details:
            if isinstance(item, dict) and item.get("reason") == "ACCOUNT_NOT_LINKED":
                redirect_uri: str | None = None
                metadata = item.get("metadata")
                if isinstance(metadata, dict):
                    raw_uri = metadata.get("redirect_uri")
                    if isinstance(raw_uri, str) and raw_uri.startswith("https://"):
                        redirect_uri = raw_uri
                return True, redirect_uri

    if "ACCOUNT_NOT_LINKED" in str(error.get("message", "")):
        return True, None
    return False, None


class ScopedGoogleHealthProtocol(Protocol):
    """Structural interface implemented by tenant-scoped Google Health clients."""

    telegram_user_id: int

    async def create_nutrition_log(self, payload: dict[str, Any]) -> str: ...

    async def create_hydration_log(self, payload: dict[str, Any]) -> str: ...

    async def batch_delete(self, data_type: str, names: list[str]) -> dict[str, Any]: ...

    async def reconcile(
        self,
        data_type: str,
        *,
        filter_expr: str | None = None,
        page_size: int = 25,
    ) -> list[dict[str, Any]]: ...

    async def daily_rollup(
        self,
        data_type: str,
        *,
        start_local: datetime,
        end_local: datetime,
        window_size_days: int = 1,
        page_size: int | None = None,
    ) -> list[dict[str, Any]]: ...


class ScopedGoogleHealthClient:
    """Tenant-scoped wrapper binding GoogleHealthClient calls to a specific user & locale."""

    def __init__(
        self,
        parent: GoogleHealthClient,
        *,
        telegram_user_id: int,
        language_code: str = "en",
    ) -> None:
        self._parent = parent
        self.telegram_user_id = telegram_user_id
        self.language_code = language_code

    async def create_nutrition_log(self, payload: dict[str, Any]) -> str:
        return await self._parent.create_nutrition_log(
            payload,
            telegram_user_id=self.telegram_user_id,
            language_code=self.language_code,
        )

    async def create_hydration_log(self, payload: dict[str, Any]) -> str:
        return await self._parent.create_hydration_log(
            payload,
            telegram_user_id=self.telegram_user_id,
            language_code=self.language_code,
        )

    async def batch_delete(self, data_type: str, names: list[str]) -> dict[str, Any]:
        return await self._parent.batch_delete(
            data_type,
            names,
            telegram_user_id=self.telegram_user_id,
            language_code=self.language_code,
        )

    async def reconcile(
        self,
        data_type: str,
        *,
        filter_expr: str | None = None,
        page_size: int = 25,
    ) -> list[dict[str, Any]]:
        return await self._parent.reconcile(
            data_type,
            filter_expr=filter_expr,
            page_size=page_size,
            telegram_user_id=self.telegram_user_id,
            language_code=self.language_code,
        )

    async def daily_rollup(
        self,
        data_type: str,
        *,
        start_local: datetime,
        end_local: datetime,
        window_size_days: int = 1,
        page_size: int | None = None,
    ) -> list[dict[str, Any]]:
        return await self._parent.daily_rollup(
            data_type,
            start_local=start_local,
            end_local=end_local,
            window_size_days=window_size_days,
            page_size=page_size,
            telegram_user_id=self.telegram_user_id,
            language_code=self.language_code,
        )
