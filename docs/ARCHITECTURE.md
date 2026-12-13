# Architecture — Mini Health Coach (`health-coach-bot`)

This document describes the functional, data, security, and deployment architecture of **Mini Health Coach**, an invite-only multi-user BYOK (Bring Your Own Key) health assistant connecting **Telegram**, **Pydantic AI**, and the **Google Health API v4**.

---

## 1. Overview & Design Principles

| Principle | Implementation | Rationale |
| --- | --- | --- |
| **Invite-Only Multi-Tenancy (`<=100`)** | `users` table with `role` (`admin`/`member`), `SHA-256` single-use `invite_tokens`, and `ON DELETE CASCADE` foreign keys across all user tables. | Supports small private groups (friends & family) with strict per-user data isolation and full offboarding. |
| **Zero Public App Ports + Tailscale Funnel** | Telegram uses outbound *long polling*; FastAPI binds to `127.0.0.1:8080` and exposes **only** `/oauth/callback` via **Tailscale Funnel**. | Enables 1-tap OAuth for invited users without exposing `/healthz`, docs, or other endpoints. |
| **SSRF-Safe BYOK AI Isolation** | Fixed allowlist (`google`, `openai`, `anthropic`, `openrouter`, `groq`, `mistral`, no `base_url`); explicit per-request `Provider(api_key=...)` without mutating `os.environ`. | Prevents SSRF and cross-tenant credential leakage in concurrent async handlers. |
| **Mandatory Encryption at Rest** | `Database.__init__` requires a valid Fernet `TOKEN_ENCRYPTION_KEY`; encrypts both `oauth_tokens` and `user_llm_config.api_key`. | Protects sensitive health tokens and user API keys in SQLite backups. |
| **Ephemeral Shared Lazy `/app/locales`** | Base English templates live in `app/i18n/templates/`; translated catalogs are generated lazily on demand in `/app/locales/<lang>/` under a per-language `asyncio.Lock`. | Avoids startup translation delays and keeps container rebuilds clean without persisting redundant translations in the DB volume. |
| **Deterministic Views & Custom Schedules** | `/today` and `/profile` run with **0 LLM calls**; `/profile` lets each user customize their weekly summary weekday & `HH:MM` in their `ZoneInfo`. | Minimizes BYOK token usage and respects each user's local schedule. |

---

## 2. System Context & Component Diagram

```mermaid
flowchart LR
    Users["Authorized Telegram Users (<=100)"]
    TG["Telegram Bot API"]
    Funnel["Tailscale Funnel (/oauth/callback only)"]
    GAuth["Google OAuth 2.0"]
    GHealth["Google Health API v4"]
    LLM["BYOK LLM Providers (Allowlist)"]

    subgraph Host["VPS / Docker Container (appuser 10001)"]
        Main["app.main (Asyncio Runner)"]
        Bot["app.telegram (Admin, Onboarding, /llm, Handlers, Callbacks, Jobs)"]
        I18n["app.i18n (Lazy Shared Cache + UserI18nView)"]
        AI["app.ai (Explicit Per-Request Factory, Router, Analyzer, Coach)"]
        GH["app.google_health (GoogleHealthClient + ScopedGoogleHealthClient)"]
        OAuth["app.oauth_server (FastAPI /healthz + /oauth/callback)"]
        DB[("SQLite WAL (Fernet Encrypted)")]
    end

    Users -->|"Messages, Photos, Voice, Commands"| TG
    TG <-->|"Outbound Long Polling"| Bot
    Users -->|"1-Tap OAuth Redirect"| Funnel
    Funnel -->|"Loopback Proxy"| OAuth
    OAuth <-->|"Code Exchange + Revoke"| GAuth
    OAuth -->|"users.getIdentity Check"| GH
    Main --> Bot
    Main --> I18n
    Main --> OAuth
    Bot --> I18n
    Bot --> AI
    Bot --> GH
    Bot --> DB
    AI -->|"Per-Request Provider(api_key=...)"| LLM
    AI --> GH
    GH <-->|"Tenant-Scoped Bearer Requests"| GHealth
```

---

## 3. Data Model (Multi-Tenant SQLite WAL)

All user-owned tables reference `users(telegram_user_id)` with `ON DELETE CASCADE` and `PRAGMA foreign_keys = ON`:

- `users`: `telegram_user_id` (PK), `username`, `display_name`, `role` (`admin`|`member`), `language_code`, `language_name`, `iana_timezone`, `weekly_summary_enabled`, `weekly_summary_day_of_week`, `weekly_summary_hour`, `weekly_summary_minute`, `last_weekly_summary_key`, `privacy_accepted_at`, timestamps.
- `invite_tokens`: `token_hash` (PK, `SHA-256` hex), `created_by`, `label`, `expires_at`, `used_by`, `used_at`.
- `user_llm_config`: `telegram_user_id` (PK/FK), `provider`, `encrypted_api_key`, `masked_api_key`, `default_model`, `fast_model`, `coach_model`, `fallback_models_json`.
- `oauth_tokens`: `telegram_user_id` (PK/FK), encrypted `access_token` & `refresh_token`, `expires_at`, `refresh_issued_at`, `scope`, `expiry_alert_sent`.
- `oauth_states`: `state` (PK), `telegram_user_id` (FK), `expires_at` (15-min TTL, single-use).
- `meal_drafts`, `logged_entries`, `user_profile`, `coach_messages`: all keyed/indexed by `telegram_user_id`.

---

## 4. Key Runtime Flows

### 4.1 3-Step Onboarding & Lazy i18n
1. **Access Gate (`group=-1`):** Unregistered users are silently ignored unless redeeming a valid `/start inv_<token>` deep-link (atomic transaction enforcing `MAX_USERS=100`).
2. **Step 1 — `/llm` (0 LLM Calls):** Users without `user_llm_config` are guided to select an allowlisted provider and send their API key (`message.delete()` removes it immediately from chat). Light online validation rejects `401`/`403`/`API_KEY_INVALID` before encrypted persistence.
3. **Step 2 — Language & Timezone:** Users without `language_code` / `iana_timezone` reply in natural language; `FAST` model parses BCP-47 + `ZoneInfo`. `I18nService.ensure_locale()` acquires a per-language `asyncio.Lock` and translates catalogs into `/app/locales/<lang>/` only if not already cached, then syncs localized `BotCommandScopeChat` commands.
4. **Step 3 — `/auth` Consent Gate & `users.getIdentity`:** `/auth` requires accepting the Privacy & Non-Medical Notice (`privacy_accepted_at`), then issues a state-bound Google OAuth link. `/oauth/callback` verifies [`users.getIdentity`](https://developers.google.com/health/reference/rest/v4/users/getIdentity) (`ACCOUNT_NOT_LINKED` revokes the token and skips persistence) before saving encrypted tokens and notifying the user in Telegram.

### 4.2 Per-User Background Jobs & Data Lifecycle Hygiene
- **In-Memory Photo Processing & Legacy Media Safety:** Meal photos are EXIF-normalized and resized in memory (zero `.jpg` files written to `media_cache/`), while `cleanup_media_files()` and `cleanup_user_media_dir()` remain active with strict `.resolve().is_relative_to(...)` boundary checks for legacy volume cleanup, `/delete_data`, and `/revoke`.
- **Periodic Data Lifecycle Cleanup (`cleanup_stale_media_job`):** Runs every 5 minutes, executing a single SQLite transaction (`Database.run_periodic_cleanup()`) that deletes expired/finalized `meal_drafts` (respecting `RetryQueue.protected_draft_ids()`), purges `logged_entries` older than `UNDO_RETENTION_DAYS` (default `7`) or already undone, purges expired/used `invite_tokens` older than 30 days, and purges expired `oauth_states`.
- **Weekly Summary Dispatcher (`weekly_summary_dispatcher_job`):** Runs every 60 seconds, evaluating each user who opted in via `/profile` and configured `(day_of_week, hour, minute)` in their `ZoneInfo` (disabled by default for new accounts). Dispatches with `asyncio.Semaphore(3)`, per-user error isolation, and records `last_weekly_summary_key` (`YYYY-Www`) **only after** Telegram delivery succeeds.
- **Conditional Testing Expiry Alert:** `check_oauth_expiry_job` is registered and executed **only** when `OAUTH_TESTING_EXPIRY_ALERT=true`.
- **Data Autonomy & Offboarding:** `/disconnect` revokes and deletes Google OAuth tokens. `/delete_data` (member) and `/revoke <id>` (admin) revoke Google tokens, cancel `RetryQueue` tasks, clear in-memory states, delete `media_cache/<user_id>/`, clear `BotCommandScopeChat`, and cascade-delete all SQLite rows (admin `/delete_data` resets personal data while preserving `role='admin'`).
