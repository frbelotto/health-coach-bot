# Architecture — Mini Health Coach (`health-coach-bot`)

This document describes the functional, data, security, and deployment architecture of **Mini Health Coach**, an invite-only multi-user BYOK (Bring Your Own Key) health assistant connecting **Telegram**, **Pydantic AI**, and the **Google Health API v4**.

---

## 1. Overview & Design Principles

| Principle | Implementation | Rationale |
| --- | --- | --- |
| **Invite-Only Multi-Tenancy (`<=100`)** | `users` table with `role` (`admin`/`member`), `SHA-256` single-use `invite_tokens`, and `ON DELETE CASCADE` foreign keys across all user tables. | Supports small private groups (friends & family) with strict per-user data isolation and full offboarding. |
| **Zero Public App Ports + Tailscale Funnel** | Telegram uses outbound *long polling*; FastAPI binds to `127.0.0.1:8080` and exposes **only** `/oauth/callback` via **Tailscale Funnel**. | Enables 1-tap OAuth for invited users without exposing `/healthz`, docs, or other endpoints. |
| **SSRF-Safe BYOK AI Isolation** | Fixed allowlist (`google`, `openai`, `anthropic`, `openrouter`, `groq`, `mistral`, no `base_url`); explicit per-request `Provider(api_key=...)` without mutating `os.environ`. | Prevents SSRF and cross-tenant credential leakage in concurrent async handlers. |
| **Mandatory Encryption at Rest** | `Database.__init__` requires a valid Fernet `TOKEN_ENCRYPTION_KEY`; encrypts all non-key personal, health, conversation, identity, OAuth token, and BYOK key columns, hashes `oauth_states.state` with `SHA-256`, and enables `PRAGMA secure_delete=ON`. | Protects sensitive health data, PII, tokens, and API keys in SQLite files and backups. |
| **Ephemeral Shared Lazy `/app/locales`** | Base English UI templates and the forwardable invite guide (`app/i18n/templates/invite_guide.html`) live in `app/i18n/templates/`; translated catalogs and `invite_guide.json` are generated lazily on demand in `/app/locales/<lang>/` under per-language `asyncio.Lock`s. | Eliminates startup translation delays, shares translations across users, and keeps container rebuilds and DB backups clean. |
| **Deterministic Views & Custom Schedules** | `/today` and `/profile` run with **0 LLM calls**; `/profile` lets each user customize their weekly summary weekday & `HH:MM` in their `ZoneInfo`. | Minimizes BYOK token usage and respects each user's local schedule. |
| **In-Memory Media & Bounded Data Lifecycle** | `handle_photo()` optimizes photos in memory (`media_paths=[]`, zero `.jpg` disk writes); `Database.run_periodic_cleanup()` runs every 5 minutes in a single transaction. | Eliminates unencrypted meal photos on disk and prevents unbounded SQLite growth across drafts, undo entries, and expired tokens. |

---

## 2. System Context & Component Diagram

```mermaid
flowchart LR
    Users["Authorized Telegram Users (<=100)"]
    TG["Telegram Bot API"]
    Funnel["Tailscale Funnel (/oauth/callback only)"]
    GAuth["Google OAuth 2.0"]
    GHealth["Google Health API v4"]
    OFF["Open Food Facts API v2"]
    LLM["BYOK LLM Providers (Allowlist)"]

    subgraph Host["VPS / Docker Container (appuser 10001)"]
        Main["app.main (Asyncio Runner, PTB_TIMEDELTA=1)"]
        Bot["app.telegram (auth, messaging, state, deps, callbacks, handlers, features/*, jobs, RetryQueue)"]
        I18n["app.i18n (_common LocalizedCacheBase, I18nService, UserI18nView, InviteGuideService)"]
        AI["app.ai (factory, context, history, personas, router, analyzer, coach, errors)"]
        GH["app.google_health (oauth, client + ScopedGoogleHealthProtocol, models, queries)"]
        OAuth["app.oauth_server (FastAPI /healthz 503 + /oauth/callback)"]
        DB[("app.db/ Package (SQLite WAL + Fernet)")]
    end

    Users -->|"Messages, Photos, Voice, Commands"| TG
    TG <-->|"Outbound Long Polling"| Bot
    Users -->|"1-Tap OAuth Redirect"| Funnel
    Funnel -->|"Loopback Proxy"| OAuth
    OAuth <-->|"Code Exchange + Revoke"| GAuth
    OAuth -->|"users.getIdentity Check"| GH
    OAuth --> DB
    Main --> Bot
    Main --> I18n
    Main --> OAuth
    Bot --> I18n
    Bot --> AI
    Bot --> GH
    Bot --> DB
    Bot <-->|"Stateless Barcode Lookup"| OFF
    AI -->|"Per-Request Provider(api_key=...)"| LLM
    AI --> GH
    GH <-->|"Tenant-Scoped Bearer Requests"| GHealth
    GH --> DB
```

---

## 3. End-to-End Functional Flows

### 3.1 Invite Redemption, 3-Step Onboarding & 1-Tap OAuth

```mermaid
sequenceDiagram
    actor User
    actor Admin
    participant TG as Telegram Group -1 / Handlers
    participant DB as SQLite WAL (Fernet)
    participant I18n as I18nService / InviteGuideService
    participant OAuth as FastAPI (/oauth/callback)
    participant GH as Google OAuth + Health API v4

    Admin->>TG: /invite [--lang locale] [--no-guide] [label]
    TG->>DB: create_invite_token (SHA-256 hash, TTL)
    TG-->>Admin: Msg 1: Admin summary (label, URL, UTC expiry, X/100)
    TG->>I18n: render_invite_guide(target_locale, llm_config=requester_llm)
    I18n-->>TG: Cached/lazy localized Telegram HTML guide (URL + TTL + setup steps)
    TG-->>Admin: Msg 2: Forwardable HTML guide (zero admin metadata)

    User->>TG: /start inv_<token>
    TG->>DB: redeem_invite_token (atomic lock + MAX_USERS=100)
    DB-->>TG: status=ok (member role)
    TG-->>Admin: New user notification + X/100 capacity
    TG-->>User: Step 1 of 3 — Select AI provider (/llm)

    User->>TG: Pick provider + paste API key
    TG->>TG: message.delete() removes key from chat
    TG->>TG: validate_provider_api_key (15s probe, rejects 401/403)
    TG->>DB: save_user_llm_config (Fernet encrypted)
    TG-->>User: Step 2 of 3 — Reply with language & city/timezone

    User->>TG: Natural-language locale + city
    TG->>I18n: parse_onboarding_input (user FAST model)
    TG-->>User: Confirmation card [Confirm] [Try again]
    User->>TG: Tap [Confirm]
    TG->>DB: update_user_locale (language_code, iana_timezone)
    TG->>I18n: ensure_locale() under per-language asyncio.Lock
    I18n-->>TG: Cached /app/locales/<lang>/ + BotCommandScopeChat

    opt Optional Coach Style Picker (non-blocking)
        TG-->>User: Coach Style selector (5 presets / Custom / Keep Default)
        User->>TG: Tap preset, enter Custom prompt, or Keep Default
        TG->>DB: update_user_coach_settings (Fernet-encrypted custom_prompt)
    end

    User->>TG: /auth
    TG-->>User: Privacy & Non-Medical Notice [I Understand & Continue]
    User->>TG: Tap [I Understand & Continue]
    TG->>DB: mark_privacy_accepted + save_oauth_state (15m TTL)
    TG-->>User: 1-tap Google OAuth link

    User->>GH: Authorize 5 Google Health scopes
    GH-->>OAuth: Redirect to Funnel /oauth/callback?code=...&state=...
    OAuth->>DB: consume_oauth_state (single-use)
    OAuth->>GH: Exchange code -> GET /v4/users/me/identity
    alt 400 ACCOUNT_NOT_LINKED
        OAuth->>GH: revoke_google_token (skip persistence)
        OAuth-->>User: HTML error + Google Health setup link (escaped)
        OAuth-->>TG: Notify user in Telegram
    else Account Linked
        OAuth->>DB: save_oauth_tokens (Fernet encrypted)
        OAuth-->>User: Success HTML page (no-store headers)
        OAuth-->>TG: Notify user in Telegram
    end
```

### 3.2 Meal Logging, In-Memory Photo Processing, Atomic Rollback & Bounded Undo

```mermaid
sequenceDiagram
    actor User
    participant TG as Telegram Handlers & Callbacks
    participant DB as SQLite WAL
    participant GH as ScopedGoogleHealthClient
    participant AI as Meal Analyzer (DEFAULT)

    User->>TG: Send meal photo / voice / text
    TG->>TG: optimize_image_bytes in memory (<=1280px JPEG, 0 disk writes)
    par Load Lightweight Context & Coach Style
        TG->>DB: get_user_profile + get_user_llm_config + optional 7d saved tips (limit=5)
        TG->>GH: get_meal_context_bundle (4 rollups + optional 7d nutrition-log reconcile)
    end
    TG->>AI: analyze_new_meal (BinaryContent + profile + context + CoachBehaviorConfig)
    AI-->>TG: MealAnalysisResult (nutrients, coach_tip, optional HENI life_impact_minutes) + history
    TG->>DB: create_meal_draft (status='active', media_paths=[])
    TG-->>User: Preview + coach_tip + optional HENI + [Save] [Group/Split] [Cancel]

    opt Iterative Refinement
        User->>TG: Send text or voice adjustment
        TG->>AI: refine_meal (message_history_json + CoachBehaviorConfig)
        AI-->>TG: Updated MealAnalysisResult + message_history_json
        TG->>DB: update_meal_draft
        TG-->>User: Updated preview
    end

    User->>TG: Tap [Save to Google Health]
    TG->>GH: create_nutrition_log / create_hydration_log
    alt Partial Failure
        GH-->>TG: GoogleHealthAPIError / GoogleHealthAuthError
        TG->>GH: batch_delete(created_resource_names)
        TG-->>User: Sanitized error + rollback status
    else All Entries Created
        TG->>DB: create_logged_entry (encrypted coach_tip if 7d memory ON) + delete_meal_draft
        Note over DB: logged_entries.draft_id transitions to NULL (ON DELETE SET NULL)
        TG->>GH: get_today_meal_context (0 LLM calls)
        TG-->>User: Saved confirmation + daily totals + [Undo] button
    end

    opt Post-Save Undo (within UNDO_RETENTION_DAYS)
        User->>TG: Tap [Undo]
        alt Entry exists and belongs to user
            TG->>GH: batch_delete(logged_entries.resource_names)
            TG->>DB: delete_logged_entry(entry.id)
            TG-->>User: callbacks.undo_success
        else Already undone, purged, or unauthorized
            TG-->>User: callbacks.undo_expired
        end
    end
```

### 3.3 Health Coach Q&A, `/today`, `/summary` & `/barcode`

- **`/today` (0 LLM Calls):** `get_daily_summary()` queries Google Health API v4 across nutrition (calories, macros, fiber, sugar, saturated fat, sodium, individual meals), hydration, `total-calories`, `active-zone-minutes`, `sedentary-period`, sleep, workouts, and optional body/recovery metrics (`weight`, `body-fat`, `height`, resting HR, HRV, VO2 max). Missing/ungranted `health_metrics_and_measurements.readonly` permissions degrade gracefully on HTTP `403`, and `format_daily_summary()` renders adaptive Telegram HTML deterministically.
- **`/summary` & Weekly Dispatcher (1 LLM Call):** `get_health_range_summary()` pre-fetches 7 days of metrics and passes `preloaded_summary` into `generate_weekly_summary_text()` (`ModelRole.COACH`) so the report completes in a single tool-free request, modulated by the user's active `CoachPersona` and evaluating adherence against `active_plan` when configured.
- **Health Coach Chat (`run_coach_chat`), 7-Day Memory, HENI & Strategy:**
  - `CoachBehaviorConfig` (`app/ai/personas.py`) modulates tone across all 3 AI touchpoints (meal `coach_tip`, Coach chat, and `/summary` / weekly job) while enforcing immutable safety, factual, and Telegram formatting guardrails (`custom_prompt` is wrapped in `<custom_style_preference>`).
  - **7-Day Meal & Tip Memory** (opt-in, OFF by default): meal analysis executes 1 parallel `nutrition-log` `reconcile` call (`page_size=1000`, compacted to ~300–500 tokens) and injects up to 5 saved `logged_entries.coach_tip` entries from the last 7 days (`coach_tip` is persisted only when enabled and purged on Undo). Coach chat injects only up to 5 recent saved tips from the last 7 days (`RECENT_TIPS_PREFIX`).
  - **HENI Life Impact** (opt-in, OFF by default): meal analysis optionally populates `life_impact_minutes` in the same LLM call and renders it in meal previews only (omitted for plain water and zero-LLM `/barcode` previews).
  - **Strategy & Reality Check (`run_strategy_reality_check`):** Pre-fetches 30 days of Google Health telemetry (`STRATEGY_CONTEXT_PREFIX`), degrades gracefully if disconnected, and proposes concrete daily targets for conversational confirmation before saving `active_plan` via `update_user_profile_context`.
  - Before saving `coach_messages` to SQLite, `sanitize_history_for_storage()` strips binary media and injected snapshot/profile/tips/strategy context parts.
- **Stateless `/barcode` Lookup:** `decode_barcode_async()` decodes EAN/UPC locally via `zxing-cpp` + `Pillow` (0 image tokens) and queries Open Food Facts API v2 (`0` LLM calls when no consumption text is given; `1` `DEFAULT` call only when natural-language portion scaling text is supplied).

---

## 4. Multi-Tenant Data Model (SQLite WAL)

All user-owned tables reference `users(telegram_user_id)` with `ON DELETE CASCADE` and `PRAGMA foreign_keys = ON`. `logged_entries.draft_id` references `meal_drafts(id)` with `ON DELETE SET NULL` so finalized drafts can be deleted immediately on save without breaking post-save Undo.

```mermaid
erDiagram
    USERS ||--o{ INVITE_TOKENS : "creates (CASCADE)"
    USERS ||--o| USER_LLM_CONFIG : "configures (CASCADE)"
    USERS ||--o| OAUTH_TOKENS : "owns (CASCADE)"
    USERS ||--o{ OAUTH_STATES : "initiates (CASCADE)"
    USERS ||--o{ MEAL_DRAFTS : "drafts (CASCADE)"
    USERS ||--o{ LOGGED_ENTRIES : "logs (CASCADE)"
    USERS ||--o| USER_PROFILE : "maintains (CASCADE)"
    USERS ||--o| COACH_MESSAGES : "stores (CASCADE)"
    USERS ||--o{ PENDING_ANNOUNCEMENTS : "queues (CASCADE)"
    MEAL_DRAFTS |o--o{ LOGGED_ENTRIES : "links (SET NULL)"
```

| Table | Key / Relations | Stored Columns & Purpose |
| --- | --- | --- |
| `users` | `telegram_user_id` (PK) | `role` (`admin`\|`member`), Fernet-encrypted `username`, `display_name`, & `coach_custom_prompt`, `language_code`, `language_name`, `iana_timezone`, `weekly_summary_enabled` (`0` default), `weekly_summary_day_of_week` (`0..6`), `weekly_summary_hour` (`0..23`), `weekly_summary_minute` (`0..59`), `last_weekly_summary_key` (`YYYY-Www`), `privacy_accepted_at`, `last_announced_at`, `coach_persona` (`'gentle_nutritionist'` default), `coach_history_feedback_enabled` (`0` default), `coach_life_impact_enabled` (`0` default), `created_at`, `updated_at`. |
| `invite_tokens` | `token_hash` (PK), `created_by` (FK) | `SHA-256` hex digest of raw invite token, Fernet-encrypted `label`, `expires_at`, `used_by`, `used_at`, `created_at`. |
| `user_llm_config` | `telegram_user_id` (PK/FK) | `provider`, `api_key_encrypted` (Fernet), `default_model`, `fast_model`, `coach_model`, `fallback_models_json`, `updated_at`. (`masked_api_key` is computed in memory on `UserLLMConfig`, never persisted.) |
| `oauth_tokens` | `telegram_user_id` (PK/FK) | Fernet-encrypted `access_token` & `refresh_token`, `expires_at`, `refresh_issued_at`, `scope`, `expiry_alert_sent`, `updated_at`. |
| `oauth_states` | `state` (PK), `telegram_user_id` (FK) | `SHA-256` hex digest of single-use anti-CSRF state bound to a user with 15-minute `expires_at`. |
| `meal_drafts` | `id` (PK), `telegram_user_id` (FK) | `chat_id`, `preview_message_id`, `status`, `granularity_mode`, Fernet-encrypted `draft_json`, `message_history_json`, & `media_paths_json` (`'[]'`), `created_at`, `updated_at`, `expires_at`; index `idx_meal_drafts_user_status`. |
| `logged_entries` | `id` (PK), `draft_id` (FK `SET NULL`), `telegram_user_id` (FK) | `data_type`, Fernet-encrypted `resource_names_json`, `summary_text`, & `coach_tip`, `meal_type`, `created_at`. Presence of a row represents an active undoable entry within `UNDO_RETENTION_DAYS` (no `undone` column). |
| `user_profile` | `telegram_user_id` (PK/FK) | Fernet-encrypted `goal`, `dietary_preferences`, `restrictions`, `notes`, `routine_and_training`, & `active_plan`, `updated_at`. |
| `coach_messages` | `telegram_user_id` (PK/FK) | Fernet-encrypted `messages_json` (sanitized Pydantic AI conversation history), `updated_at`. |
| `pending_announcements` | `id` (PK), `telegram_user_id` (FK) | Fernet-encrypted `message_text`, `deliver_after` (next `09:00` local in UTC), `created_at`; index `idx_pending_announcements_due`. |

Startup `Database._run_schema_migrations()` applies idempotent `PRAGMA table_info(...)` + `ALTER TABLE ... ADD COLUMN` upgrades before `_verify_existing_ciphertext_key()` and `_migrate_plaintext_fields_in_conn()`.

---

## 5. BYOK AI Architecture, 3-Tier Routing & Retry Queue

### 5.1 SSRF-Safe Allowlist & Per-Request Isolation (`app/ai/providers.py`, `app/ai/factory.py`)
- **Fixed Allowlist (`AllowedProvider`):** `google`, `openai`, `anthropic`, `openrouter`, `groq`, and `mistral` with **no custom `base_url`**.
- **Model Identifier Validation (`sanitize_model_name`):** Enforces `^[A-Za-z0-9._/-]{1,128}$`, strips optional matching `<provider>:` prefixes, and rejects whitespace, control chars, `://`, `..`, `@`, and `http:`/`https:`/`file:` schemes.
- **Online Key Verification (`validate_provider_api_key`):** Runs a 15-second `max_tokens=64` probe on the provider's `fast_model` (treating `OutputTokenLimitExceeded` as valid auth). Rejects `401`/`403`/auth markers (`KeyValidationStatus.INVALID_KEY`), while allowing save with a warning on transient `429`/`503`/timeout responses (`KeyValidationStatus.TRANSIENT_WARNING`).
- **Per-Request Client Construction:** `build_single_model()` and `build_model()` instantiate explicit `Provider(api_key=...)` objects per request without mutating `os.environ`.

### 5.2 3-Tier `ModelRole` Routing & `FallbackModel`
- `ModelRole.FAST` — intent routing (`classify_intent`), onboarding language/timezone parsing (`parse_onboarding_input`), lazy i18n catalog translation/repair (`translate_all_catalogs` with `DEFAULT` fallback repair pass), and `/announce` per-locale translation (`translate_announcement_text`).
- `ModelRole.DEFAULT` — multimodal meal analysis/refinement (`analyze_new_meal`, `refine_meal`) and `/barcode` consumption scaling.
- `ModelRole.COACH` — Health Coach Q&A (`run_coach_chat`), 30-day Strategy & Reality Check (`run_strategy_reality_check`), and weekly summary prose (`generate_weekly_summary_text`).
- `FallbackModel` uses `_should_fallback_on_exception()` to advance on `ModelAPIError`, `NotImplementedError`, and unsupported-media `UserError`/`RuntimeError`, while **stopping immediately** on `AIErrorKind.INVALID_API_KEY`.

### 5.3 Transient AI Error Classifier, Live Progress & `RetryQueueService` (`app/ai/errors.py`, `app/telegram/progress.py`, `app/telegram/retry_queue.py`)
- `keep_typing()` and `ProgressTracker` (`app/telegram/progress.py`) keep `ChatAction.TYPING` active every `4s` during I/O and LLM calls, send an immediate silent (`disable_notification=True`) progress reply for AI-backed flows (including `prof:strategy` and cold `resolve_user_i18n()` catalog regeneration), and edit it to `progress.still_working` after `15s` if still running—deleting the bubble on success or permanent error so users receive a single clean notification.
- `classify_ai_error()` flattens `BaseExceptionGroup` / `FallbackExceptionGroup` failures into `AUTO_RETRY` (`503`, `429` rate limit, `5xx`, connection/timeouts), `MANUAL_RETRY` (`ModelQuotaExceededError`), or `NONE` (`INVALID_API_KEY` on `401`/`403`/auth markers, or permanent failures).
- `RetryQueueService` adopts the active `ProgressTracker` bubble (`handoff()`) so transient failures edit the same message into the retry card (zero duplicates), queues failed closures in memory with progressive backoff `(120, 300, 900, 1800, 3600)` seconds (`2m → 5m → 15m → 30m → 60m`) plus `±10%` jitter, and updates the card live on automatic retry start (`ai_retry.retrying_attempt`) and intermediate reschedules (`ai_retry.retry_failed_rescheduled`), bounded by per-user `asyncio.Lock`, global `asyncio.Semaphore(3)`, `5` pending tasks per user, `100` global pending tasks, and `24h` `AWAITING_MANUAL` TTL.
- Active queued draft refinements are exposed via `protected_draft_ids()` so periodic cleanup does not delete drafts waiting for retry, and `cancel_all_for_user()` cancels queued tasks immediately on `/revoke` and `/delete_data`.

### 5.4 Bounded `concurrent_updates` & Per-User Serialization (`app/main.py`, `app/telegram/concurrency.py`, `app/db/`)
- `build_telegram_application()` enables bounded `.concurrent_updates(16)` so slow LLM or Google Health calls for one user never block update delivery for other users.
- `UserLockManager` (`app/telegram/concurrency.py`) is the single lock manager shared across `bot_data["user_locks"]`, onboarding, `/llm`, `/profile`, `/announce`, stateful handlers/callbacks, and `RetryQueueService`, acquiring the per-user lock **before** media downloads (`get_file()`) to bound memory and serialize mutations to `meal_drafts`, `coach_messages`, and ephemeral setup states with automatic idle lock cleanup.
- **Deadlock safety:** `answer_callback_safe()`, `cancel_retry:`, `retry_now:` outer dispatch (since `execute_task()` acquires the same lock), `/today`, `/start`, `/auth`, and non-mutating admin reads stay outside the per-user lock.
- `Database._connect()` sets `PRAGMA busy_timeout=5000` (and `timeout=5.0`) alongside `PRAGMA journal_mode=WAL` in `init()` and explicit `BEGIN IMMEDIATE` transactions in `redeem_invite_token()` to prevent `database is locked` errors and capacity races under concurrent multi-user writes.

---

## 6. Per-User Background Jobs & Data Lifecycle Hygiene

- **Periodic Data Lifecycle Cleanup (`cleanup_stale_media_job`):** Scheduled every `300s` (first run `60s` after startup). Purges expired `AWAITING_MANUAL` retry tasks in memory, then executes `Database.run_periodic_cleanup()` in a **single SQLite transaction** to:
  1. Collect residual `media_paths_json` and delete expired active `meal_drafts` (respecting `RetryQueueService.protected_draft_ids()`) plus any legacy `saved`/`cancelled`/`expired` rows.
  2. Delete `logged_entries` older than `UNDO_RETENTION_DAYS` (default `7`, range `1..90`).
  3. Purge expired or already-used `invite_tokens` older than `30` days (`INVITE_TOKEN_PURGE_DAYS`).
  4. Purge expired `oauth_states`.
  5. Purge stale `pending_announcements` older than `7` days.
- **In-Memory Photo Processing & Legacy Media Safety:** `handle_photo()` keeps resized JPEGs in memory (`media_paths=[]`) while `refine_meal()` preserves `BinaryContent` inside `message_history_json`. `cleanup_media_files()` and `cleanup_user_media_dir()` remain active with `.resolve().is_relative_to(...)` path checks for legacy `media_cache/<user_id>/` cleanup, `/delete_data`, and `/revoke`.
- **Weekly Summary Dispatcher (`weekly_summary_dispatcher_job`):** Polls every `60s` (first run `15s`) for users who opted in via `/profile` and configured `(day_of_week, hour, minute)` in their `ZoneInfo` (disabled by default for new accounts). Executes under `asyncio.Semaphore(3)` with per-user error isolation and persists `last_weekly_summary_key` (`YYYY-Www`) after delivery or terminal failure (auth error, `Forbidden`, or cancelled/exhausted retry) to prevent 1-minute retry loops.
- **Manual `/announce` & Business-Hours Queue (`pending_announcement_dispatcher_job`):** Admins trigger broadcasts manually via `/announce` with an instant preview-and-confirm flow (single-use 30m draft, global broadcast lock, per-locale FAST translation on send, `Semaphore(3)` + `0.05s` throttle + `RetryAfter` backoff). Recipients in `09:00–18:00` local time receive immediately; off-hours recipients are queued encrypted in `pending_announcements` and flushed every `15m` (`900s`) once their `09:00` local window opens. A persistent `24h` cooldown (`users.last_announced_at`) + queue dedup prevents repeat spam.
- **i18n Cache Invalidation & Multi-User Command Sync:** `I18nService` persists a `manifest.json` SHA-256 hash map alongside cached catalogs so any template text edit triggers lazy re-translation, and `resolve_user_i18n()` tracks `bot_data["synced_command_hashes"]` so every user sharing a locale refreshes their `BotCommandScopeChat` menu once per updated template hash.
- **Conditional Testing Expiry Alert:** `check_oauth_expiry_job` (`6h` interval) is registered and executed **only** when `OAUTH_TESTING_EXPIRY_ALERT=true`.
- **Data Autonomy & Offboarding:** `/disconnect` revokes and deletes Google OAuth tokens. `/delete_data` (member) and `/revoke <id>` (admin) revoke Google tokens, cancel `RetryQueueService` tasks, clear in-memory states, delete `media_cache/<user_id>/`, clear `BotCommandScopeChat`, and cascade-delete all SQLite rows (admin `/delete_data` calls `reset_user_personal_data()` to wipe personal data while preserving `role='admin'`).

---

## 7. Security Architecture & Trust Boundaries

- **Invite-Only RBAC & Anti-Oracle Tokens:** Only `ADMIN_TELEGRAM_USER_ID` starts registered (`role='admin'`). Group `-1` (`handle_onboarding_message`) silently drops unauthorized updates unless redeeming `/start inv_<token>`. Tokens are stored strictly as `SHA-256` hashes, checked under an invite lock enforcing `MAX_USERS=100`, return uniform failure messages, and block admin self-revocation.
- **Tenant-Scoped Queries & Callbacks:** All database reads/mutations, `ScopedGoogleHealthClient`, and callback handlers verify `telegram_user_id` ownership before mutating or returning records.
- **Mandatory Encryption & Filesystem Permissions:** `Database.__init__` rejects missing/invalid `TOKEN_ENCRYPTION_KEY`; all non-key personal, health, conversation, identity, OAuth token, and BYOK key columns are Fernet-encrypted at rest, `oauth_states.state` is stored as a `SHA-256` hex digest, `PRAGMA secure_delete=ON` zeroes deleted/overwritten pages, and SQLite directories/files are restricted to `0o700`/`0o600` on POSIX hosts. **Trust boundary:** application-managed encryption protects isolated DB files and backups, while host `root` with access to `.env` (`TOKEN_ENCRYPTION_KEY`) retains operational decryption capability.
- **Secret Handling & Log Hygiene:** `Settings` wraps core secrets in `SecretStr` with `hide_input_in_errors=True`; `/llm` deletes the user's raw key message immediately upon receipt (`message.delete()`); `httpx`, `httpcore`, `httpx2`, and `httpcore2` loggers are clamped to `WARNING`; `/invite` logs omit personal labels; and the global Telegram error handler logs only `update_id` rather than full `Update` payloads.
- **OAuth & Tailscale Funnel Hardening:** FastAPI binds to `127.0.0.1:8080` on the host with Swagger/ReDoc disabled and only `/oauth/callback` exposed via Tailscale Funnel (`/oauth/start` and `/authcode` removed; `/healthz` returns `503` when SQLite `check_health()` fails). [`users.getIdentity`](https://developers.google.com/health/reference/rest/v4/users/getIdentity) verifies account linkage before saving tokens; partial scopes are supported gracefully; all rendered HTML escapes dynamic values with `html.escape()` and sets `Cache-Control: no-store`, `Pragma: no-cache`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, and `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'`.
- **Telegram Delivery Chunking (`>4096` chars):** `send_message_safe()` and `reply_html_safe()` split oversized replies cleanly while `/users` performs line-aware HTML chunking to stay within Telegram's 4096-character limit.
- **Google Health `dailyRollUp` Windowing:** `GoogleHealthClient.daily_rollup()` automatically chunks ranges exceeding **14 days** for `calories-in-heart-rate-zone`, `heart-rate`, `active-minutes`, and `total-calories`, and **90 days** for all other data types, per the [`dailyRollUp` REST reference](https://developers.google.com/health/reference/rest/v4/users.dataTypes.dataPoints/dailyRollUp).
- **English-Only `/llm` & `onboarding.json`:** `/llm` setup and initial `onboarding.json` prompts intentionally remain in English because they run **before** the user has configured a BYOK key or completed language selection, keeping onboarding deterministic and zero-LLM.
- **Parallel VPS Staging:** Staging runs in parallel as an isolated Compose stack with a separate bot token, database volume, encrypted `.env`, and loopback OAuth port so production stays untouched during validation.
- **Locale Path-Traversal Protection:** `normalize_language_code()` enforces `^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$` and rejects `..`, `/`, `\`, and NUL bytes before resolving `/app/locales/<lang>/`.
- **Container Hardening:** Runs as unprivileged `USER appuser` (`10001:10001`) with `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, `health-coach-data:/app/data` named volume, and bounded `json-file` log rotation (`10m × 3 = 30 MB` cap).
- **Coach Style Prompt-Injection & Guardrail Boundaries:** User-supplied `users.coach_custom_prompt` (<= 300 chars, Fernet-encrypted) is wrapped in `<custom_style_preference>` untrusted delimiters and subordinated to `_IMMUTABLE_GUARDRAILS`. Persona switches and coaching toggles are strictly UI-driven (`/profile` → **Coach Style**) and cannot be modified via LLM tools or free-text chat.
- **Admin `/announce` Safeguards:** Broadcasts enforce `is_admin(...)` and draft-owner checks (`draft.admin_user_id == user.id`), a 30-minute single-use draft TTL, a shared `asyncio.Lock` across manual sends and the 15-minute queue dispatcher, a 24-hour anti-spam cooldown per user, and zero announcement body or PII logging.

---

## 8. Architecture Decision Records (ADRs)

### ADR-01: Telegram Long Polling vs. Webhooks
- **Decision:** Use `python-telegram-bot` outbound *long polling*.
- **Rationale:** Works behind NAT and strict VPS firewalls with zero open inbound ports.
- **Trade-off:** Minor periodic polling keepalive traffic.

### ADR-02: Tailscale Funnel (`/oauth/callback` Only) vs. Tailscale Serve / Public Reverse Proxy
- **Decision:** Bind FastAPI to `127.0.0.1:8080` on the host and expose **only** `/oauth/callback` via `tailscale funnel --bg --set-path /oauth/callback http://127.0.0.1:8080/oauth/callback`.
- **Rationale:** Invited friends and family do not need Tailscale installed on their phones to complete 1-tap Google OAuth, while `/healthz`, OpenAPI docs, and the rest of the container remain unreachable from the internet.
- **Trade-off:** `/oauth/callback` is publicly reachable on the tailnet's Funnel hostname and therefore relies on single-use 15-minute `oauth_states`, `users.getIdentity` validation, HTML escaping, and strict security response headers.

### ADR-03: Multi-Tenant SQLite (`WAL` + `ON DELETE CASCADE`) + Mandatory Column-Level Fernet Encryption vs. External Database
- **Decision:** Keep embedded SQLite with `aiosqlite`, `PRAGMA busy_timeout=5000`, `PRAGMA journal_mode=WAL`, `PRAGMA foreign_keys=ON`, `ON DELETE CASCADE`, `PRAGMA secure_delete=ON`, `SHA-256` hashing for `invite_tokens` and `oauth_states`, and mandatory `TOKEN_ENCRYPTION_KEY` Fernet encryption across all non-key personal, health, conversation, identity, and credential columns (with an idempotent, fail-fast one-way startup migration + `VACUUM` / `wal_checkpoint(TRUNCATE)` for legacy plaintext databases).
- **Rationale:** Up to 100 private users require zero extra database containers, zero DB password management, atomic single-transaction cleanup, and simple backups (`health-coach-data` volume + `.env` key), while protecting all sensitive user and health data at rest without blocking SQL key/index queries.
- **Trade-off:** Vertical single-node design; losing `TOKEN_ENCRYPTION_KEY` renders all encrypted profiles, identity fields, conversation history, drafts, tokens, and BYOK keys unrecoverable; host `root` with `.env` access retains operational decryption capability; and upgrading a legacy plaintext database is one-way (downgrading requires restoring a pre-upgrade backup).

### ADR-04: SSRF-Safe BYOK Allowlist (`Provider(api_key=...)`) vs. Shared `.env` Keys or Custom `base_url`
- **Decision:** Require each user to supply their own key from a 6-provider allowlist (`AllowedProvider`) via `/llm`, disallow custom `base_url` endpoints, and pass explicit `Provider(api_key=...)` instances per request.
- **Rationale:** Eliminates shared quota contention across users, prevents SSRF attacks against internal VPS/cloud metadata endpoints, and prevents cross-tenant key leakage via `os.environ` in async code.
- **Trade-off:** Self-hosted custom endpoints (such as local Ollama URLs) are intentionally excluded in multi-user mode.

### ADR-05: Ephemeral Shared Lazy `/app/locales` Cache for UI & Forwardable Invite Guide
- **Decision:** Store only English templates in the image (`app/i18n/templates/`, including `invite_guide.html`) and translate UI catalogs and the forwardable invite guide lazily on demand into `/app/locales/<lang>/` using the requesting user's `FAST` model under a per-language `asyncio.Lock` (with Telegram HTML + placeholder validation, a 1-shot `DEFAULT` repair retry on validation failure, uncached English fallback, and a separate admin-only fallback notice on `/invite`).
- **Rationale:** Eliminates startup translation delays, shares translations across users speaking the same language, keeps `/invite` onboarding messages lightweight with zero PDF/font dependencies, and guarantees clean cache invalidation across upgrades without polluting `health-coach-data`.
- **Trade-off:** After a container rebuild, the first request or `/invite` in a non-English locale incurs a one-time translation call.

### ADR-06: 3-Tier `ModelRole` Presets, `FallbackModel`, and Closure-Based `RetryQueueService`
- **Decision:** Initialize each BYOK provider with curated `DEFAULT` / `FAST` / `COACH` / `FALLBACKS` presets (customizable in `/llm`), guard `FallbackModel` against masking invalid-key errors, and wrap AI workflows in `RetryQueueService`.
- **Rationale:** Optimizes free-tier latency and quota consumption while gracefully recovering from transient `503`/`429`/timeout blips without losing user context or draft state.
- **Trade-off:** In-memory retry tasks do not survive container restarts; queued users simply resend their message after a deploy.

### ADR-07: In-Memory Photo Processing & Bounded Data Lifecycle Hygiene
- **Decision:** Process meal photos strictly in memory (`media_paths=[]`), delete `meal_drafts` immediately on save/cancel (`logged_entries.draft_id` `ON DELETE SET NULL`), drop `logged_entries.undone` in favor of deleting rows on Undo, and run a unified 5-minute `Database.run_periodic_cleanup()` honoring `UNDO_RETENTION_DAYS` (default `7`) and `INVITE_TOKEN_PURGE_DAYS` (`30`).
- **Rationale:** Eliminates unencrypted meal photos on disk, ensures clicking an expired or already-undone Undo button returns a truthful `callbacks.undo_expired` message, and bounds SQLite growth automatically.
- **Trade-off:** Undo availability is bounded by `UNDO_RETENTION_DAYS` (configurable `1..90` days).

### ADR-08: Prompt-Modulated Coach Personas, Opt-In 7-Day Memory/HENI & 30-Day Strategy
- **Decision:** Implement 5 curated Coach personas plus encrypted Custom mode (`CoachBehaviorConfig`), opt-in 7-Day Meal & Tip Memory (`get_meal_context_bundle` + `get_recent_coach_tips`), and opt-in HENI Life Impact (`life_impact_minutes`) inside existing single-call LLM prompts, while pre-fetching 30 days of Google Health telemetry (`format_30d_strategy_telemetry`) for conversational Strategy & Plan confirmation.
- **Rationale:** Delivers rich personalization and longitudinal coaching with zero extra LLM calls on meal analysis, predictable BYOK token budgets (~300–500 tokens for 7d memory), and immutable safety/factual guardrails.
- **Trade-off:** Clearing `coach_messages` on persona switch drops prior chat turns (while preserving `/profile` and Google Health data), and 7-day memory adds one parallel Google Health `reconcile` call when enabled.

### ADR-09: Manual `/announce` with Local Business-Hours Queueing & 24h Cooldown
- **Decision:** Provide an admin-only `/announce` preview-and-confirm workflow that translates once per eligible recipient locale via the admin's `FAST` model, delivers immediately within each user's `09:00–18:00` local window, queues off-hours recipients encrypted in `pending_announcements` for `09:00` local delivery, and enforces a 24-hour per-user cooldown.
- **Rationale:** Lets admins communicate operational updates respectfully across timezones without waking off-hours users, hitting Telegram flood limits, or spamming recipients.
- **Trade-off:** Off-hours recipients wait until their next `09:00` local window (polled every 15 minutes), and translation falls back to the admin's original text if the admin has no `/llm` key configured.

---

## 9. References

- [Google Health API Setup & Onboarding](https://developers.google.com/health/setup)
- [Google Health API Scopes](https://developers.google.com/health/scopes)
- [`users.getIdentity` REST Reference](https://developers.google.com/health/reference/rest/v4/users/getIdentity)
- [`users.dataTypes.dataPoints.dailyRollUp` REST Reference](https://developers.google.com/health/reference/rest/v4/users.dataTypes.dataPoints/dailyRollUp)
- [`users.dataTypes.dataPoints.reconcile` REST Reference](https://developers.google.com/health/reference/rest/v4/users.dataTypes.dataPoints/reconcile)
- [Troubleshooting `400 ACCOUNT_NOT_LINKED`](https://developers.google.com/health/troubleshooting#412-precondition-failed)
