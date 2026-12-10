# Security Policy

## Threat Model

Mini Health Coach is designed as a **single-user, self-hosted personal assistant** running on a private server or local machine. It handles sensitive personal data:

- Google Health OAuth 2.0 access and refresh tokens
- Meal photos, voice notes, nutrition logs, sleep, and exercise summaries
- Telegram Bot API token and Google AI Studio API key

Because this is a private single-tenant service, the primary threats are:

1. **Unauthorized Telegram access** — another Telegram user discovering the bot username and sending commands or prompts.
2. **OAuth callback & token exposure** — CSRF, reflected XSS, or cached OAuth callback responses exposing authorization codes or errors.
3. **At-rest credential and media exposure** — plaintext tokens in SQLite backups, overly permissive file modes on shared hosts, or lingering meal photos/audio in caches or draft history.
4. **Secret leakage in logs, exceptions, or container builds** — secrets printed via `repr()`/tracebacks, raw OAuth responses echoed to HTTP clients, or `.env`/`data/` copied into Docker images.

## Trust Boundaries & Controls

- **Telegram User Allowlist:** Every incoming update (messages, photos, voice notes, callback queries, and commands) is gated against `ALLOWED_TELEGRAM_USER_ID`. Unauthorized users are rejected immediately.
- **Loopback + Tailscale Serve OAuth:** The FastAPI OAuth server binds to `127.0.0.1` by default (`0.0.0.0` only inside Docker where `docker-compose.yml` publishes `127.0.0.1:8080:8080`). It is intended to be exposed only via a private Tailscale Serve HTTPS endpoint or local SSH tunnel, never directly on a public interface. OAuth `state` tokens are cryptographically random, single-use, and expire after 15 minutes.
- **OAuth Callback Hardening:** Callback errors are HTML-escaped (`html.escape`) to prevent reflected XSS, and OAuth responses include `Cache-Control: no-store`, `Pragma: no-cache`, `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`.
- **Fernet At-Rest Encryption:** When `TOKEN_ENCRYPTION_KEY` is configured, Google OAuth `access_token` and `refresh_token` are encrypted with `cryptography.fernet.Fernet` before being written to SQLite.
- **POSIX File Permissions:** On POSIX systems, the SQLite parent directory is restricted to `0o700` and the database file (plus `-wal` and `-shm` files when present) to `0o600`.
- **Ephemeral Media & Draft Scrubbing:** Downloaded photos and audio are stored temporarily in `MEDIA_CACHE_DIR` and deleted when drafts are saved, cancelled, or expired. Periodic cleanup also scrubs `message_history_json` (which can contain base64-encoded media) on non-active drafts.
- **Sanitized Logs & Errors:** Sensitive configuration fields use `pydantic.SecretStr` so they are masked in `repr()`/debug output. OAuth token exchange and refresh failures log only HTTP status codes and safe OAuth `error` codes, never raw response bodies or tokens.
- **Hardened Non-Root Container:** The Docker container runs as unprivileged `USER appuser` (`10001:10001`), keeps application code and `.venv` read-only (owned by `root`), restricts writable ownership to `/app/data` (`health-coach-data` named volume) and `/app/locales`, and runs with `cap_drop: [ALL]` and `security_opt: [no-new-privileges:true]`.
- **Docker Build Isolation:** `.dockerignore` excludes `.env`, `data/`, `*.db*`, `media_cache/`, `.git/`, and local caches from Docker build contexts.

## Operator Checklist Before Deploying

- [ ] Set a strong, unique `ALLOWED_TELEGRAM_USER_ID` (never leave it at `0` or a placeholder).
- [ ] Generate and set `TOKEN_ENCRYPTION_KEY` using `Fernet.generate_key()` before running `/auth`.
- [ ] Keep `OAUTH_HOST=127.0.0.1` (or loopback port binding in `docker-compose.yml`) and terminate TLS privately via Tailscale Serve or an SSH tunnel.
- [ ] Verify `.env` permissions (`chmod 600 .env`) and never commit `.env` or `data/` to version control.
- [ ] Review Google Cloud OAuth consent screen settings and keep the app in Testing mode with only your Google account listed as a test user.

## Reporting a Vulnerability

If you discover a security issue in this repository:

1. **Do not** open a public GitHub issue with exploit details, tokens, or reproduction payloads against a live instance.
2. Report the vulnerability privately to the repository maintainer via GitHub Security Advisories (Private Vulnerability Reporting) or direct private contact.
3. Include a clear description of the issue, affected files/versions, and steps to reproduce so it can be patched promptly.
