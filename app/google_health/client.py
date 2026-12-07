from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx2

from app.config import Settings
from app.db import Database, OAuthTokenRecord
from app.google_health.models import build_civil_datetime

if TYPE_CHECKING:
    from app.i18n.service import I18nService

logger = logging.getLogger(__name__)

GOOGLE_HEALTH_BASE_URL = "https://health.googleapis.com/v4"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"


class GoogleHealthAuthError(RuntimeError):
    """OAuth authentication error (missing, expired, or revoked token)."""

    def __init__(self, message: str, *, error_key: str = "session_expired") -> None:
        super().__init__(message)
        self.error_key = error_key


class GoogleHealthAPIError(RuntimeError):
    """HTTP error returned by Google Health API v4."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"Google Health API HTTP {status_code}: {message}")
        self.status_code = status_code
        self.message = message


def _extract_oauth_error_code(resp: httpx2.Response) -> str:
    """Extract only the safe OAuth error code from a token endpoint error response."""
    try:
        payload = resp.json()
        if isinstance(payload, dict) and payload.get("error"):
            return str(payload["error"])
    except Exception:
        pass
    return "unknown_error"


class GoogleHealthClient:
    """Async HTTP client for Google Health API v4 with on-demand OAuth refresh."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        http_client: httpx2.AsyncClient | None = None,
        i18n: I18nService | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self._http = http_client or httpx2.AsyncClient(timeout=25.0)
        self._owns_http = http_client is None
        self._i18n = i18n
        self._refresh_lock = asyncio.Lock()

    async def close(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def _refresh_access_token(self, current: OAuthTokenRecord) -> str:
        async with self._refresh_lock:
            # Re-read from DB in case another coroutine already refreshed it
            latest = await self.db.get_oauth_tokens()
            if latest and latest.expires_at > datetime.now(UTC) + timedelta(seconds=30):
                return latest.access_token

            resp = await self._http.post(
                GOOGLE_TOKEN_URL,
                data={
                    "client_id": self.settings.google_client_id,
                    "client_secret": self.settings.google_client_secret.get_secret_value(),
                    "refresh_token": current.refresh_token,
                    "grant_type": "refresh_token",
                },
            )
            if resp.status_code >= 400:
                error_code = _extract_oauth_error_code(resp)
                logger.warning(
                    "Failed to refresh OAuth access token (status=%s, error=%s)",
                    resp.status_code,
                    error_code,
                )
                raise GoogleHealthAuthError(
                    "OAuth session expired or revoked. Use /auth in Telegram to reconnect.",
                    error_key="session_expired",
                )

            data = resp.json()
            new_access = data.get("access_token")
            if not new_access:
                raise GoogleHealthAuthError(
                    "OAuth refresh response did not include access_token.",
                    error_key="missing_access_token",
                )

            new_refresh = data.get("refresh_token") or current.refresh_token
            expires_in = int(data.get("expires_in", 3600))
            scope = str(data.get("scope") or current.scope)

            await self.db.save_oauth_tokens(
                access_token=new_access,
                refresh_token=new_refresh,
                expires_in_seconds=expires_in,
                scope=scope,
                reset_refresh_issued_at=bool(data.get("refresh_token")),
            )
            return str(new_access)

    async def _get_valid_access_token(self, force_refresh: bool = False) -> str:
        tokens = await self.db.get_oauth_tokens()
        if not tokens:
            raise GoogleHealthAuthError(
                "Google Health account is not connected yet. Use /auth in Telegram to authorize.",
                error_key="not_connected",
            )
        if force_refresh or tokens.expires_at <= datetime.now(UTC) + timedelta(seconds=30):
            return await self._refresh_access_token(tokens)
        return tokens.access_token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{GOOGLE_HEALTH_BASE_URL}{path}"
        token = await self._get_valid_access_token(force_refresh=False)

        for attempt in range(3):
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }
            if self._i18n and self._i18n.is_configured:
                headers["Accept-Language"] = self._i18n.language_code
            resp = await self._http.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
            )

            if resp.status_code == 401 and attempt == 0:
                token = await self._get_valid_access_token(force_refresh=True)
                continue

            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                await asyncio.sleep(0.8 * (attempt + 1))
                continue

            if resp.status_code >= 400:
                raise GoogleHealthAPIError(resp.status_code, resp.text)

            if not resp.content:
                return {}
            return dict(resp.json())

        raise GoogleHealthAPIError(500, "Maximum retry attempts exceeded.")

    # ------------------------------------------------------------------
    # Write and Delete
    # ------------------------------------------------------------------
    async def create_nutrition_log(self, payload: dict[str, Any]) -> str:
        data = await self._request(
            "POST",
            "/users/me/dataTypes/nutrition-log/dataPoints",
            json_body=payload,
        )
        name = data.get("response", {}).get("name") or data.get("name")
        if not name:
            raise GoogleHealthAPIError(500, f"Unexpected response creating nutrition-log: {data}")
        return str(name)

    async def create_hydration_log(self, payload: dict[str, Any]) -> str:
        data = await self._request(
            "POST",
            "/users/me/dataTypes/hydration-log/dataPoints",
            json_body=payload,
        )
        name = data.get("response", {}).get("name") or data.get("name")
        if not name:
            raise GoogleHealthAPIError(500, f"Unexpected response creating hydration-log: {data}")
        return str(name)

    async def batch_delete(self, data_type: str, names: list[str]) -> dict[str, Any]:
        if not names:
            return {}
        return await self._request(
            "POST",
            f"/users/me/dataTypes/{data_type}/dataPoints:batchDelete",
            json_body={"names": names},
        )

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------
    async def reconcile(
        self,
        data_type: str,
        *,
        filter_expr: str | None = None,
        page_size: int = 25,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        next_page_token: str | None = None
        capped_page_size = (
            min(max(page_size, 1), 25) if data_type in ("sleep", "exercise") else page_size
        )

        while True:
            params: dict[str, Any] = {
                "pageSize": capped_page_size,
            }
            if filter_expr:
                params["filter"] = filter_expr
            if next_page_token:
                params["pageToken"] = next_page_token

            data = await self._request(
                "GET",
                f"/users/me/dataTypes/{data_type}/dataPoints:reconcile",
                params=params,
            )
            results.extend(data.get("dataPoints", []))
            next_page_token = data.get("nextPageToken") or None
            if not next_page_token:
                break

        return results

    async def daily_rollup(
        self,
        data_type: str,
        *,
        start_local: datetime,
        end_local: datetime,
        window_size_days: int = 1,
        page_size: int | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        next_page_token: str | None = None
        base_body: dict[str, Any] = {
            "range": {
                "start": build_civil_datetime(start_local),
                "end": build_civil_datetime(end_local),
            },
            "windowSizeDays": window_size_days,
        }
        if page_size is not None:
            base_body["pageSize"] = page_size

        while True:
            body = dict(base_body)
            if next_page_token:
                body["pageToken"] = next_page_token
            data = await self._request(
                "POST",
                f"/users/me/dataTypes/{data_type}/dataPoints:dailyRollUp",
                json_body=body,
            )
            results.extend(data.get("rollupDataPoints", []))
            next_page_token = data.get("nextPageToken") or None
            if not next_page_token:
                break

        return results
