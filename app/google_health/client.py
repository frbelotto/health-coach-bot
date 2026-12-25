from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx2

from app.config import Settings
from app.db import Database, OAuthTokenRecord
from app.google_health.models import build_civil_datetime
from app.google_health.oauth import GOOGLE_TOKEN_URL, extract_oauth_error_code

logger = logging.getLogger(__name__)

GOOGLE_HEALTH_BASE_URL = "https://health.googleapis.com/v4"
_SHORT_ROLLUP_DATA_TYPES = frozenset(
    {"total-calories", "calories-in-heart-rate-zone", "heart-rate", "active-minutes"}
)
_MAX_SHORT_ROLLUP_DAYS = 14
_MAX_DEFAULT_ROLLUP_DAYS = 90
_MAX_PAGINATION_PAGES = 50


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


def _is_account_not_linked_response(resp: httpx2.Response) -> tuple[bool, str | None]:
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


class GoogleHealthClient:
    """Async HTTP client for Google Health API v4 with per-user on-demand OAuth refresh."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self._http = http_client or httpx2.AsyncClient(timeout=25.0)
        self._owns_http = http_client is None
        self._refresh_locks: dict[int, asyncio.Lock] = {}

    @property
    def http_client(self) -> httpx2.AsyncClient:
        """Expose the underlying shared HTTP client for OAuth token exchange."""
        return self._http

    def _get_refresh_lock(self, telegram_user_id: int) -> asyncio.Lock:
        lock = self._refresh_locks.get(telegram_user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._refresh_locks[telegram_user_id] = lock
        return lock

    def refresh_lock(self, telegram_user_id: int) -> asyncio.Lock:
        """Return the per-user lock coordinating OAuth token persistence and refreshes."""
        return self._get_refresh_lock(telegram_user_id)

    def discard_refresh_lock(self, telegram_user_id: int) -> None:
        """Remove an offboarded user's refresh lock when it is no longer held."""
        lock = self._refresh_locks.get(telegram_user_id)
        if lock is not None and not lock.locked():
            self._refresh_locks.pop(telegram_user_id, None)

    def for_user(
        self, telegram_user_id: int, language_code: str = "en"
    ) -> ScopedGoogleHealthClient:
        """Return a tenant-scoped client bound to the given user and language."""
        return ScopedGoogleHealthClient(
            self,
            telegram_user_id=telegram_user_id,
            language_code=language_code or "en",
        )

    async def close(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def verify_account_linked(self, access_token: str) -> dict[str, Any]:
        """Verify Google Health account linkage via GET /v4/users/me/identity."""
        try:
            resp = await self._http.get(
                f"{GOOGLE_HEALTH_BASE_URL}/users/me/identity",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/json",
                },
            )
        except httpx2.HTTPError as exc:
            raise GoogleHealthAPIError(
                0, f"Transport error verifying Google Health identity: {exc.__class__.__name__}"
            ) from exc
        if resp.status_code == 400:
            not_linked, redirect_uri = _is_account_not_linked_response(resp)
            if not_linked:
                raise GoogleHealthAccountNotLinkedError(
                    "Google account is not linked to Google Health yet.",
                    redirect_uri=redirect_uri,
                )
        if resp.status_code in (401, 403):
            raise GoogleHealthAuthError(
                "OAuth token rejected while verifying Google Health identity.",
                error_key="session_expired",
            )
        if resp.status_code >= 400:
            raise GoogleHealthAPIError(resp.status_code, resp.text)
        if not resp.content:
            return {}
        try:
            return dict(resp.json())
        except ValueError as exc:
            raise GoogleHealthAPIError(
                resp.status_code, "Invalid JSON returned by Google Health identity endpoint."
            ) from exc

    async def _refresh_access_token(
        self,
        current: OAuthTokenRecord,
        *,
        failed_access_token: str | None = None,
    ) -> str:
        """Refresh a user's Google OAuth access token under a per-user lock.

        Intent:
            Serialize token refreshes per user, honor forced refreshes after HTTP
            401 responses, avoid resurrecting disconnected tokens, and distinguish
            transient token-endpoint failures from revoked grants.
        """
        user_id = current.telegram_user_id
        async with self._get_refresh_lock(user_id):
            latest = await self.db.get_oauth_tokens(user_id)
            if latest is None:
                raise GoogleHealthAuthError(
                    "Google Health account is not connected yet. Use /auth in Telegram to authorize.",
                    error_key="not_connected",
                )
            if latest.expires_at > datetime.now(UTC) + timedelta(seconds=30) and (
                failed_access_token is None or latest.access_token != failed_access_token
            ):
                return latest.access_token

            resp: httpx2.Response | None = None
            for attempt in range(2):
                try:
                    resp = await self._http.post(
                        GOOGLE_TOKEN_URL,
                        data={
                            "client_id": self.settings.google_client_id,
                            "client_secret": self.settings.google_client_secret.get_secret_value(),
                            "refresh_token": latest.refresh_token,
                            "grant_type": "refresh_token",
                        },
                    )
                except httpx2.HTTPError as exc:
                    if attempt == 0:
                        await asyncio.sleep(0.5)
                        continue
                    raise GoogleHealthAPIError(
                        0, f"OAuth token endpoint transport error: {exc.__class__.__name__}"
                    ) from exc

                if resp.status_code >= 500:
                    if attempt == 0:
                        await asyncio.sleep(0.5)
                        continue
                    raise GoogleHealthAPIError(
                        resp.status_code,
                        "Temporary error from Google OAuth token endpoint.",
                    )
                break

            if resp is None:
                raise GoogleHealthAPIError(500, "Failed to reach Google OAuth token endpoint.")

            if resp.status_code >= 400:
                error_code = extract_oauth_error_code(resp)
                logger.warning(
                    "Failed to refresh OAuth access token for user=%s (status=%s, error=%s)",
                    user_id,
                    resp.status_code,
                    error_code,
                )
                raise GoogleHealthAuthError(
                    "OAuth session expired or revoked. Use /auth in Telegram to reconnect.",
                    error_key="session_expired",
                )

            try:
                data = resp.json()
            except ValueError as exc:
                raise GoogleHealthAuthError(
                    "OAuth refresh response did not contain valid JSON.",
                    error_key="missing_access_token",
                ) from exc
            new_access = data.get("access_token")
            if not new_access:
                raise GoogleHealthAuthError(
                    "OAuth refresh response did not include access_token.",
                    error_key="missing_access_token",
                )

            new_refresh = data.get("refresh_token") or latest.refresh_token
            expires_in = int(data.get("expires_in", 3600))
            scope = str(data.get("scope") or latest.scope)

            await self.db.save_oauth_tokens(
                user_id,
                access_token=new_access,
                refresh_token=new_refresh,
                expires_in_seconds=expires_in,
                scope=scope,
                reset_refresh_issued_at=bool(data.get("refresh_token")),
            )
            return str(new_access)

    async def _get_valid_access_token(
        self,
        telegram_user_id: int,
        *,
        force_refresh: bool = False,
        failed_access_token: str | None = None,
    ) -> str:
        tokens = await self.db.get_oauth_tokens(telegram_user_id)
        if not tokens:
            raise GoogleHealthAuthError(
                "Google Health account is not connected yet. Use /auth in Telegram to authorize.",
                error_key="not_connected",
            )
        if force_refresh or tokens.expires_at <= datetime.now(UTC) + timedelta(seconds=30):
            return await self._refresh_access_token(
                tokens,
                failed_access_token=failed_access_token,
            )
        return tokens.access_token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        telegram_user_id: int,
        language_code: str | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retry_on_server_error: bool = True,
    ) -> dict[str, Any]:
        url = f"{GOOGLE_HEALTH_BASE_URL}{path}"
        token = await self._get_valid_access_token(telegram_user_id, force_refresh=False)
        refreshed_after_401 = False
        transient_attempts = 0

        while True:
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }
            if language_code:
                headers["Accept-Language"] = language_code
            try:
                resp = await self._http.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                )
            except httpx2.HTTPError as exc:
                if retry_on_server_error and transient_attempts < 2:
                    transient_attempts += 1
                    await asyncio.sleep(0.8 * transient_attempts)
                    continue
                raise GoogleHealthAPIError(
                    0, f"Transport error calling Google Health API: {exc.__class__.__name__}"
                ) from exc

            if resp.status_code == 401:
                if not refreshed_after_401:
                    refreshed_after_401 = True
                    token = await self._get_valid_access_token(
                        telegram_user_id,
                        force_refresh=True,
                        failed_access_token=token,
                    )
                    continue
                raise GoogleHealthAuthError(
                    "OAuth session expired or revoked. Use /auth in Telegram to reconnect.",
                    error_key="session_expired",
                )

            if resp.status_code == 400:
                not_linked, redirect_uri = _is_account_not_linked_response(resp)
                if not_linked:
                    raise GoogleHealthAccountNotLinkedError(
                        "Google account is not linked to Google Health yet.",
                        redirect_uri=redirect_uri,
                    )

            if (
                retry_on_server_error
                and resp.status_code in (429, 500, 502, 503, 504)
                and transient_attempts < 2
            ):
                transient_attempts += 1
                await asyncio.sleep(0.8 * transient_attempts)
                continue

            if resp.status_code >= 400:
                raise GoogleHealthAPIError(resp.status_code, resp.text)

            if not resp.content:
                return {}
            try:
                return dict(resp.json())
            except ValueError as exc:
                raise GoogleHealthAPIError(
                    resp.status_code, "Invalid JSON response from Google Health API."
                ) from exc

    # ------------------------------------------------------------------
    # Write and Delete
    # ------------------------------------------------------------------
    async def _create_data_point(
        self,
        data_type: str,
        payload: dict[str, Any],
        *,
        telegram_user_id: int,
        language_code: str | None = None,
    ) -> str:
        """Create a single Google Health data point and extract its resource name safely."""
        data = await self._request(
            "POST",
            f"/users/me/dataTypes/{data_type}/dataPoints",
            telegram_user_id=telegram_user_id,
            language_code=language_code,
            json_body=payload,
            retry_on_server_error=False,
        )
        response_obj = data.get("response")
        name = (response_obj.get("name") if isinstance(response_obj, dict) else None) or data.get(
            "name"
        )
        if not name:
            raise GoogleHealthAPIError(500, f"Unexpected response creating {data_type}: {data}")
        return str(name)

    async def create_nutrition_log(
        self,
        payload: dict[str, Any],
        *,
        telegram_user_id: int,
        language_code: str | None = None,
    ) -> str:
        return await self._create_data_point(
            "nutrition-log",
            payload,
            telegram_user_id=telegram_user_id,
            language_code=language_code,
        )

    async def create_hydration_log(
        self,
        payload: dict[str, Any],
        *,
        telegram_user_id: int,
        language_code: str | None = None,
    ) -> str:
        return await self._create_data_point(
            "hydration-log",
            payload,
            telegram_user_id=telegram_user_id,
            language_code=language_code,
        )

    async def batch_delete(
        self,
        data_type: str,
        names: list[str],
        *,
        telegram_user_id: int,
        language_code: str | None = None,
    ) -> dict[str, Any]:
        if not names:
            return {}
        return await self._request(
            "POST",
            f"/users/me/dataTypes/{data_type}/dataPoints:batchDelete",
            telegram_user_id=telegram_user_id,
            language_code=language_code,
            json_body={"names": names},
        )

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------
    async def _paginate(
        self,
        method: str,
        path: str,
        *,
        data_type: str,
        label: str,
        items_key: str,
        telegram_user_id: int,
        language_code: str | None = None,
        base_params: dict[str, Any] | None = None,
        base_body: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Walk ``nextPageToken`` pages with loop protection up to ``_MAX_PAGINATION_PAGES``."""
        results: list[dict[str, Any]] = []
        next_page_token: str | None = None
        seen_tokens: set[str] = set()

        for _ in range(_MAX_PAGINATION_PAGES):
            params = dict(base_params) if base_params is not None else None
            body = dict(base_body) if base_body is not None else None
            if next_page_token:
                if params is not None:
                    params["pageToken"] = next_page_token
                elif body is not None:
                    body["pageToken"] = next_page_token

            data = await self._request(
                method,
                path,
                telegram_user_id=telegram_user_id,
                language_code=language_code,
                params=params,
                json_body=body,
            )
            results.extend(data.get(items_key, []))
            next_page_token = data.get("nextPageToken") or None
            if not next_page_token or next_page_token in seen_tokens:
                break
            seen_tokens.add(next_page_token)
        else:
            logger.warning("Stopped %s pagination for %s after max pages", label, data_type)

        return results

    async def reconcile(
        self,
        data_type: str,
        *,
        telegram_user_id: int,
        language_code: str | None = None,
        filter_expr: str | None = None,
        page_size: int = 25,
    ) -> list[dict[str, Any]]:
        capped_page_size = (
            min(max(page_size, 1), 25) if data_type in ("sleep", "exercise") else page_size
        )
        base_params: dict[str, Any] = {"pageSize": capped_page_size}
        if filter_expr:
            base_params["filter"] = filter_expr
        return await self._paginate(
            "GET",
            f"/users/me/dataTypes/{data_type}/dataPoints:reconcile",
            data_type=data_type,
            label="reconcile",
            items_key="dataPoints",
            telegram_user_id=telegram_user_id,
            language_code=language_code,
            base_params=base_params,
        )

    async def daily_rollup(
        self,
        data_type: str,
        *,
        telegram_user_id: int,
        start_local: datetime,
        end_local: datetime,
        window_size_days: int = 1,
        page_size: int | None = None,
        language_code: str | None = None,
    ) -> list[dict[str, Any]]:
        """Query ``dailyRollUp`` while respecting Google Health API v4 max range limits.

        Constraints:
            - Splits ranges exceeding 14 days (for ``total-calories``,
              ``calories-in-heart-rate-zone``, ``heart-rate``, ``active-minutes``)
              or 90 days (for all other data types) into compliant windows.
        """
        max_days = (
            _MAX_SHORT_ROLLUP_DAYS
            if data_type in _SHORT_ROLLUP_DATA_TYPES
            else _MAX_DEFAULT_ROLLUP_DAYS
        )
        results: list[dict[str, Any]] = []
        chunk_start = start_local

        while chunk_start < end_local or (chunk_start == start_local == end_local):
            chunk_end = min(chunk_start + timedelta(days=max_days), end_local)
            base_body: dict[str, Any] = {
                "range": {
                    "start": build_civil_datetime(chunk_start),
                    "end": build_civil_datetime(chunk_end),
                },
                "windowSizeDays": window_size_days,
            }
            if page_size is not None:
                base_body["pageSize"] = min(page_size, max_days)

            results.extend(
                await self._paginate(
                    "POST",
                    f"/users/me/dataTypes/{data_type}/dataPoints:dailyRollUp",
                    data_type=data_type,
                    label="dailyRollUp",
                    items_key="rollupDataPoints",
                    telegram_user_id=telegram_user_id,
                    language_code=language_code,
                    base_body=base_body,
                )
            )
            if chunk_end >= end_local:
                break
            chunk_start = chunk_end

        return results
