from __future__ import annotations

import logging
import secrets
from urllib.parse import urlencode

import httpx2
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import Settings
from app.db import Database

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"

GOOGLE_HEALTH_SCOPES = [
    "https://www.googleapis.com/auth/googlehealth.nutrition.writeonly",
    "https://www.googleapis.com/auth/googlehealth.nutrition.readonly",
    "https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly",
    "https://www.googleapis.com/auth/googlehealth.sleep.readonly",
]


async def build_authorization_url(settings: Settings, db: Database) -> str:
    """Gera a URL OAuth 2.0 com proteção anti-CSRF via state persistido no SQLite."""
    state = secrets.token_urlsafe(24)
    await db.save_oauth_state(state, ttl_minutes=15)

    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": " ".join(GOOGLE_HEALTH_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


async def exchange_code_for_tokens(
    *,
    code: str,
    settings: Settings,
    db: Database,
    http_client: httpx2.AsyncClient | None = None,
) -> None:
    """Troca authorization_code por access_token + refresh_token e salva no SQLite."""
    payload = {
        "code": code.strip(),
        "client_id": settings.google_client_id,
        "client_secret": settings.google_client_secret,
        "redirect_uri": settings.google_redirect_uri,
        "grant_type": "authorization_code",
    }

    owns_client = http_client is None
    client = http_client or httpx2.AsyncClient(timeout=20.0)
    try:
        resp = await client.post(GOOGLE_TOKEN_URL, data=payload)
        if resp.status_code >= 400:
            logger.error("Erro na troca de código OAuth (%s): %s", resp.status_code, resp.text)
            raise HTTPException(
                status_code=400,
                detail=f"Falha ao trocar authorization_code: {resp.text}",
            )
        data = resp.json()
    finally:
        if owns_client:
            await client.aclose()

    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")
    expires_in = int(data.get("expires_in", 3600))
    scope = str(data.get("scope", " ".join(GOOGLE_HEALTH_SCOPES)))

    if not access_token:
        raise HTTPException(status_code=400, detail="Resposta OAuth sem access_token.")

    if not refresh_token:
        existing = await db.get_oauth_tokens()
        if existing and existing.refresh_token:
            refresh_token = existing.refresh_token
        else:
            raise HTTPException(
                status_code=400,
                detail="Google não retornou refresh_token. Refaça com prompt=consent.",
            )

    await db.save_oauth_tokens(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in_seconds=expires_in,
        scope=scope,
        reset_refresh_issued_at=True,
    )


def create_oauth_app(settings: Settings, db: Database) -> FastAPI:
    """Cria a aplicação FastAPI local (escutando apenas via Tailscale / loopback)."""
    app = FastAPI(title="Mini Health Coach OAuth", docs_url=None, redoc_url=None)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/oauth/start")
    async def oauth_start() -> RedirectResponse:
        if not settings.google_client_id or not settings.google_client_secret:
            raise HTTPException(
                status_code=500,
                detail="GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET não configurados.",
            )
        url = await build_authorization_url(settings, db)
        return RedirectResponse(url=url)

    @app.get("/oauth/callback", response_class=HTMLResponse)
    async def oauth_callback(
        code: str | None = Query(default=None),
        state: str | None = Query(default=None),
        error: str | None = Query(default=None),
    ) -> HTMLResponse:
        if error:
            return HTMLResponse(
                content=(
                    "<h2>Autorização cancelada ou negada</h2>"
                    f"<p>Erro informado pelo Google: <code>{error}</code></p>"
                    "<p>Volte ao Telegram e use <code>/auth</code> para tentar novamente.</p>"
                ),
                status_code=400,
            )

        if not code or not state:
            raise HTTPException(status_code=400, detail="Parâmetros code/state ausentes.")

        valid_state = await db.consume_oauth_state(state)
        if not valid_state:
            raise HTTPException(status_code=400, detail="State inválido ou expirado.")

        await exchange_code_for_tokens(code=code, settings=settings, db=db)

        return HTMLResponse(
            content=(
                "<html><body style='font-family: -apple-system, sans-serif; padding: 24px;'>"
                "<h2>✅ Google Health conectado!</h2>"
                "<p>Os tokens foram salvos com segurança na sua VPS.</p>"
                "<p>Você já pode fechar esta aba e voltar para o Telegram.</p>"
                "</body></html>"
            )
        )

    return app
