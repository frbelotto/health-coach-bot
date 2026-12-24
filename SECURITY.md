# Security Policy

## Threat Model

Mini Health Coach is a **private, invite-only multi-user BYOK (Bring Your Own Key) platform** (capped at 100 users) running on a self-hosted VPS. It processes sensitive multi-tenant data:

- Per-user Google Health OAuth 2.0 access and refresh tokens
- Per-user BYOK AI provider API keys (`google`, `openai`, `anthropic`, `openrouter`, `groq`, `mistral`)
- Per-user meal photos, voice notes, nutrition logs, sleep, workouts, and body metrics
- Telegram Bot API token and Google OAuth client credentials

Primary threats addressed by the architecture:

1. **Unauthorized Telegram access & privilege escalation** — uninvited users discovering the bot, or invited members attempting admin commands (`/invite`, `/users`, `/revoke`, `/announce`, or `ann:*` broadcast confirmation callbacks) or tampering with another user's drafts/callbacks/profile.
2. **Credential & API key leakage** — plaintext keys in SQLite, `os.environ` cross-user leakage, API keys lingering in Telegram chat history, or secret exposure in logs/exceptions.
3. **OAuth CSRF, account hijacking & unlinked Google Health accounts** — stolen/replayed `state` parameters, unlinked Google accounts failing silently after consent, or reflected XSS on callback error pages.
4. **SSRF & path traversal** — user-supplied arbitrary LLM `base_url` endpoints, malicious `language_code` locale paths, or cross-user `media_cache` path access.
5. **Lingering temporary data** — unencrypted meal photos persisted on disk, unbounded retention of finalized/expired drafts, undo entries, invite tokens, or orphaned data after `/revoke` or `/delete_data`.

## Trust Boundaries & Controls

- **Invite-Only Access & RBAC:** Only `ADMIN_TELEGRAM_USER_ID` starts registered (`role='admin'`). Members join exclusively via single-use, 7-day invite tokens stored as `SHA-256` hashes (never plaintext), with uniform error responses to prevent token oracles and a hard `MAX_USERS=100` cap. Admin commands enforce `role == 'admin'` and block admin self-revocation.
- **Tenant-Scoped Queries & Callbacks:** All `meal_drafts`, `logged_entries`, `user_profile`, `coach_messages`, `user_llm_config`, `oauth_tokens`, `oauth_states`, and `pending_announcements` queries filter by `telegram_user_id` and use `ON DELETE CASCADE` foreign keys. Callback handlers verify resource ownership before mutating or returning data, and `/announce` callbacks (`ann:confirm:*` / `ann:cancel:*`) enforce `is_admin(...)`, single-use draft ownership (`draft.admin_user_id == user.id`), and a 30-minute draft TTL.
- **SSRF-Safe BYOK Isolation:** `/llm` restricts providers to a fixed allowlist (`google`, `openai`, `anthropic`, `openrouter`, `groq`, `mistral`) with **no custom `base_url`**. The bot deletes the user's API key message immediately upon receipt (`message.delete()`), never mutates `os.environ`, and passes explicit per-request `Provider(api_key=...)` instances.
- **Mandatory Encryption at Rest & Secret Hygiene:** `TOKEN_ENCRYPTION_KEY` is strictly required at startup (`Database.__init__` rejects missing/invalid keys). All non-key personal, health, conversation, and identity fields (`users.username`, `users.display_name`, `users.coach_custom_prompt`, `invite_tokens.label`, `user_profile.*`, `coach_messages.messages_json`, `meal_drafts.draft_json/message_history_json/media_paths_json`, `logged_entries.summary_text/resource_names_json/coach_tip`, `pending_announcements.message_text`), plus `oauth_tokens` and `user_llm_config.api_key_encrypted`, are encrypted with Fernet before persistence in SQLite (`0o700` directory and `0o600` DB/WAL/SHM permissions on POSIX hosts). `oauth_states.state` is stored strictly as a `SHA-256` hex digest (never plaintext). Connections enable `PRAGMA secure_delete = ON`, and `Database.init()` performs an idempotent, fail-fast startup migration of legacy plaintext rows followed by a one-time `VACUUM` + `PRAGMA wal_checkpoint(TRUNCATE)`. **Trust boundary:** application-managed encryption protects isolated SQLite files and backups at rest, while host `root` with simultaneous access to `.env` (`TOKEN_ENCRYPTION_KEY`) retains operational decryption capability. Core credentials use Pydantic `SecretStr` with `hide_input_in_errors=True`, `httpx`/`httpcore`/`httpx2`/`httpcore2` loggers are clamped to `WARNING`, `/invite` logs omit personal labels, `/announce` logs omit announcement message bodies and recipient PII, and the global Telegram error handler logs only `update_id` rather than raw `Update` payloads.
- **Coach Style Prompt-Injection & Safety Guardrails:** User-supplied `users.coach_custom_prompt` (capped at 300 characters, Fernet-encrypted at rest) is wrapped inside explicit `<custom_style_preference>` untrusted-input delimiters and subordinated to immutable system guardrails (`_IMMUTABLE_GUARDRAILS`): never fabricate Google Health metrics, never encourage extreme calorie restriction/disordered eating/self-harm, preserve non-medical boundaries and strict output schemas, and restrict roast styles to food choices only. Persona and coaching toggles are strictly UI-driven (`/profile` → **Coach Style**) and cannot be altered via LLM tool calls or free-text chat.
- **Tailscale Funnel & OAuth Hardening:** FastAPI binds to `127.0.0.1:8080` on the host, exposing **only** `/oauth/callback` via `tailscale funnel --bg --set-path /oauth/callback http://127.0.0.1:8080/oauth/callback` (`/oauth/start` and `/authcode` are removed). OAuth `state` tokens are single-use, expire in 15 minutes, and bind to `telegram_user_id`. On callback, [`users.getIdentity`](https://developers.google.com/health/reference/rest/v4/users/getIdentity) verifies Google Health linkage (`ACCOUNT_NOT_LINKED` revokes the token immediately without saving). Callback HTML escapes all dynamic values (`html.escape`) and sets `Cache-Control: no-store`, `Pragma: no-cache`, `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`.
- **In-Memory Media & Locale Path Safety:** Meal photos are optimized in memory without writing `.jpg` files to `media_cache/`. Path boundary checks (`.resolve().is_relative_to(...)`) remain enforced for legacy `media_cache/<user_id>/` cleanup, `/delete_data`, and `/revoke`. Locale codes are strictly validated (`^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$`, normalizing primary/region casing and rejecting `..`, `/`, `\`, and NUL bytes) before touching `/app/locales`.
- **Bounded Data Lifecycle & Retention:** `meal_drafts` rows are deleted immediately on save/cancel and on expiration (unless protected by an active `RetryQueue` task). `logged_entries` rows (including conditionally persisted `coach_tip` when 7-Day Meal & Tip Memory is enabled) are deleted immediately on Undo and purged after `UNDO_RETENTION_DAYS` (default `7`). `pending_announcements` rows are deleted immediately upon delivery or `Forbidden` and purged after 7 days. Expired/used `invite_tokens` are purged after 30 days, and expired `oauth_states` are purged every 5 minutes.
- **Full Offboarding & Data Autonomy:** `/disconnect` revokes and deletes Google OAuth tokens. `/delete_data` (for members) and `/revoke` (by admin) revoke Google tokens, cancel pending `RetryQueue` tasks, clear in-memory states, delete `media_cache/<user_id>/`, clear `BotCommandScopeChat`, and cascade-delete all SQLite rows (admin `/delete_data` wipes personal data while preserving `role='admin'`).
- **Hardened Non-Root Container:** Runs as unprivileged `USER appuser` (`10001:10001`) with `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, `health-coach-data:/app/data` named volume, and bounded `json-file` log rotation (`10m × 3 = 30 MB` cap).

## Operator Checklist Before Deploying

- [ ] Set `ADMIN_TELEGRAM_USER_ID` to your numeric Telegram ID and generate a strong `TOKEN_ENCRYPTION_KEY`.
- [ ] Back up both `TOKEN_ENCRYPTION_KEY` and the `health-coach-data` Docker volume securely (losing the key renders encrypted user profiles, identity fields, conversation history, drafts, tokens, and BYOK keys unreadable).
- [ ] Expose only `/oauth/callback` via Tailscale Funnel (`tailscale funnel --bg --set-path /oauth/callback http://127.0.0.1:8080/oauth/callback`).
- [ ] Verify `.env` permissions (`chmod 600 .env`) and never commit `.env` or `data/`.
- [ ] Publish your Google Cloud OAuth app to **In Production** (external, up to 100 unverified users) or list test users explicitly in *Testing* mode (with `OAUTH_TESTING_EXPIRY_ALERT=true`).

## Reporting a Vulnerability

If you discover a security issue in this repository:

1. **Do not** open a public GitHub issue with exploit details, tokens, or reproduction payloads against a live instance.
2. Report the vulnerability privately to the repository maintainer via GitHub Security Advisories (Private Vulnerability Reporting) or direct private contact.
3. Include a clear description of the issue, affected files/versions, and steps to reproduce so it can be patched promptly.
