# Architecture — Mini Health Coach (`health-coach-bot`)

This document describes the functional, data, security, and deployment architecture of **Mini Health Coach**, a private single-user health assistant that connects **Telegram**, **Pydantic AI**, and the **Google Health API v4**.

---

## 1. Overview & Design Principles

| Principle | Implementation | Rationale |
| --- | --- | --- |
| **Single-User Private Assistant** | Every Telegram update and callback is gated by `ALLOWED_TELEGRAM_USER_ID`; all other users are ignored. | Eliminates multi-tenant complexity and prevents unauthorized access to personal health data. |
| **Zero Exposed Public Ports** | Telegram uses outbound *long polling*; FastAPI OAuth binds to `127.0.0.1:8080` and is reached privately via **Tailscale Serve** or SSH tunnel. | Removes the need for public DNS, TLS certificate management, or firewall ingress rules on the VPS. |
| **Provider-Agnostic AI** | Built on **Pydantic AI** using `<provider>:<model>` identifiers and `FallbackModel`. | Allows switching LLM providers or models via `.env` without changing application logic. |
| **Deterministic Views & Quota Optimization** | Both `/today` and `/profile` render instantaneously in escaped Telegram HTML with **zero AI calls**; meal analysis injects `/profile` + lightweight today context for a single-call `coach_tip`, Coach Q&A pre-injects today's snapshot, `/summary` runs in 1 tool-free call, photos resize to `1280px` JPEG, and UI catalogs translate **once** at onboarding. | Eliminates unnecessary LLM round-trips, preserves Free Tier quotas, and eliminates runtime UI translation overhead. |
| **Onboarding-Driven Modular i18n** | First interaction triggers a blocking English onboarding gate (handler group `-1`) that resolves BCP-47 language + `ZoneInfo` timezone, translates 3 clean JSON catalogs (`buttons.json`, `commands.json`, `messages.json`) in one structured LLM call, and locks `config.json`. | Supports any language and timezone without `.env` configuration or hardcoded UI strings, while regenerating container-layer locales automatically after rebuilds. |

---

## 2. System Context & Component Diagram

```mermaid
flowchart LR
    User["Telegram User (Phone or Desktop)"]
    TG["Telegram Bot API"]
    Tailnet["Tailscale Serve (Private HTTPS)"]
    GAuth["Google OAuth 2.0"]
    GHealth["Google Health API v4"]
    LLM["LLM Provider (Provider-Agnostic / Fallback)"]

    subgraph Host["VPS / Docker Container"]
        Main["app.main (Asyncio Runner)"]
        Bot["app.telegram (Handlers, Callbacks, Onboarding, JobQueue)"]
        I18n["app.i18n (Service, Translator, JSON Catalogs)"]
        AI["app.ai (Router, Analyzer, Coach, Factory)"]
        GH["app.google_health (Client, Queries, Models)"]
        OAuth["app.oauth_server (FastAPI on 127.0.0.1:8080)"]
        DB[("SQLite WAL + Media Cache")]
    end

    User -->|"Messages, Photos, Voice, Commands"| TG
    TG <-->|"Outbound Long Polling"| Bot
    User -->|"OAuth Consent Redirect"| Tailnet
    Tailnet -->|"Private Loopback Proxy"| OAuth
    OAuth <-->|"Auth Code & Token Exchange"| GAuth
    Main --> Bot
    Main --> I18n
    Main --> OAuth
    Bot --> I18n
    Bot --> AI
    Bot --> GH
    Bot --> DB
    AI -->|"Structured Output & Tools"| LLM
    AI --> GH
    GH <-->|"REST API (Bearer Token)"| GHealth
    OAuth --> DB
    GH --> DB
```

---

## 3. End-to-End Functional Flows

### 3.1 Meal Logging, Contextual Tip, Atomic Rollback, Post-Save Totals & Undo

```mermaid
sequenceDiagram
    actor User
    participant TG as Telegram Handlers
    participant DB as SQLite
    participant GH as Google Health Queries
    participant AI as Meal Analyzer

    User->>TG: Send meal photo / voice / text
    TG->>TG: Resize photo (max 1280px) & cache locally
    par Load Lightweight Context
        TG->>DB: get_user_profile
        TG->>GH: get_today_meal_context (4 parallel rollups)
    end
    TG->>AI: analyze_new_meal (media + active language + user_profile_context)
    AI-->>TG: MealAnalysisResult (nutrients + coach_tip) + message_history_json
    TG->>DB: Insert meal_drafts (status=active)
    TG-->>User: Preview + localized coach_tip + [Save] [Toggle Split/Merge] [Cancel]

    opt Iterative Refinement
        User->>TG: Reply with text or voice adjustment
        TG->>AI: refine_meal (previous_history_json + current_draft + user_profile_context)
        AI-->>TG: Updated MealAnalysisResult (nutrients + coach_tip) + history
        TG->>DB: Update active draft
        TG-->>User: Updated preview
    end

    User->>TG: Tap [Save to Google Health]
    TG->>GH: create_nutrition_log / create_hydration_log
    alt Partial Failure (e.g. 2nd item fails)
        GH-->>TG: Error on subsequent item
        TG->>GH: batch_delete(created_resource_names)
        TG-->>User: Sanitized rollback error message
    else All Entries Created
        TG->>DB: Mark draft saved + insert logged_entries
        TG->>TG: Delete cached media files
        TG->>GH: get_today_meal_context (deterministic totals, 0 LLM calls)
        TG-->>User: Saved confirmation + today's totals line + [Undo] button
    end

    opt Post-Save Undo
        User->>TG: Tap [Undo]
        TG->>GH: batch_delete(logged_entries.resource_names)
        TG->>DB: Mark logged_entries undone=1
        TG-->>User: Entry removed confirmation
    end
```

### 3.2 Coach Q&A with Pre-Injected Today Context, Parallel Queries & Sanitized Memory

```mermaid
sequenceDiagram
    actor User
    participant TG as Telegram Handlers
    participant Router as Intent Router
    participant Coach as Health Coach Agent
    participant GH as Google Health Queries
    participant DB as SQLite

    User->>TG: Send question (text or voice)
    TG->>Router: classify_intent
    Router-->>TG: IntentRoute (intent=coach_chat)
    TG->>DB: Load coach_messages + user_profile
    TG->>GH: Pre-fetch today's full DailyHealthSummary (in user ZoneInfo)
    TG->>Coach: run_coach_chat (trimmed history + profile + today's snapshot + deps)

    opt Needs Historical Range or Profile Update
        Coach->>GH: fetch_daily_health_data / fetch_range_health_data
        par Parallel API Calls via asyncio.gather
            GH->>GH: daily_rollup (nutrition-log incl. micros, hydration-log)
            GH->>GH: daily_rollup (total-calories, active-energy-burned, steps, active-zone-minutes, sedentary-period)
            GH->>GH: daily_rollup (daily-resting-heart-rate, daily-heart-rate-variability, daily-vo2-max)
            GH->>GH: reconcile (sleep, exercise, nutrition-log meals, 30d weight/body-fat/height)
        end
        GH-->>Coach: Consolidated WeeklyHealthSummary JSON
    end

    Coach-->>TG: Personalized plain-text response (1 LLM call for today queries)
    TG->>DB: sanitize_history_for_storage (strip audio bytes & snapshots) & save coach_messages
    TG-->>User: Coach reply
```

### 3.3 Deterministic `/today` and `/profile` (`0` LLM Calls)

```mermaid
sequenceDiagram
    actor User
    participant TG as Telegram Handlers
    participant GH as Google Health Queries
    participant FMT as Telegram HTML Formatter
    participant DB as SQLite

    alt /today
        User->>TG: /today
        TG->>GH: get_daily_summary (today in onboarding ZoneInfo)
        GH-->>TG: DailyHealthSummary
        TG->>FMT: format_daily_summary(summary, i18n=i18n)
        FMT-->>TG: Adaptive escaped Telegram HTML
        TG-->>User: Nutrition, Hydration, Energy & Activity, Sleep, Workouts, and Body & Recovery
    else /profile
        User->>TG: /profile [clear]
        TG->>DB: get_user_profile / upsert_user_profile
        TG-->>User: Deterministic localized profile + read-only Language & Timezone
    end
```

### 3.4 Onboarding & Post-Rebuild Locale Regeneration (`group=-1`)

```mermaid
flowchart TD
    Boot["app/main.py"] --> Load["I18nService.load()"]
    Load --> Cfg{"config.json<br/>exists?"}
    Cfg -- No --> GateOnb["Group -1 Onboarding Gate<br/>1st msg: English instructions (0 LLM)<br/>Text -> OnboardingParseResult + ZoneInfo<br/>Confirm -> 1 LLM call -> locales/ + config.json<br/>-> set_my_commands + weekly_summary_job"]
    Cfg -- Yes --> Poll["Start Polling + Uvicorn (/healthz immediate)"]
    Poll --> HasLoc{"3 JSONs present and<br/>keys match templates?"}
    HasLoc -- Yes --> Ready["Ready (0 LLM calls) + set_my_commands"]
    HasLoc -- No --> Regen["Background Task (Group -1 gate active)<br/>1 LLM call -> hot-swap + set_my_commands<br/>On failure: notify + retries (5m, 15m, 1h) + Retry button"]
```

### 3.5 OAuth 2.0 Flow via Tailscale Serve & Fernet Encryption

```mermaid
sequenceDiagram
    actor User
    participant TG as Telegram Handlers
    participant OAuth as FastAPI OAuth Server
    participant DB as SQLite
    participant Google as Google OAuth 2.0

    User->>TG: /auth
    TG->>DB: save_oauth_state (random state, 15m TTL)
    TG-->>User: Private Tailscale /oauth/start link + direct Google link

    User->>OAuth: GET /oauth/start (via Tailscale HTTPS)
    OAuth->>DB: save_oauth_state
    OAuth-->>User: 302 Redirect to accounts.google.com

    User->>Google: Authenticate & grant Google Health scopes (4 core + optional health metrics)
    Google-->>OAuth: GET /oauth/callback?code=...&state=...
    OAuth->>DB: consume_oauth_state (single-use anti-CSRF check)
    OAuth->>Google: POST /token (exchange code for access + refresh token)
    Google-->>OAuth: access_token + refresh_token + expires_in
    OAuth->>DB: save_oauth_tokens (Fernet-encrypted refresh_token)
    OAuth-->>User: Escaped HTML confirmation + security headers
```

### 3.6 Scheduled Background Jobs (`JobQueue`)

```mermaid
sequenceDiagram
    participant JQ as Telegram JobQueue
    participant Jobs as app.telegram.jobs
    participant DB as SQLite
    participant GH as Google Health Queries
    participant Coach as Coach Agent
    actor User

    loop Every 5 minutes
        JQ->>Jobs: cleanup_stale_media_job
        Jobs->>DB: expire_and_collect_stale_media (clears message_history_json)
        Jobs->>Jobs: _cleanup_media_files (deletes files inside media_cache_dir)
    end

    loop Every 6 hours
        JQ->>Jobs: check_oauth_expiry_job
        Jobs->>DB: get_oauth_tokens
        opt Token age >= 6 days & alert not sent
            Jobs->>DB: build_authorization_url + mark_oauth_expiry_alert_sent
            Jobs-->>User: Preventive 1-tap OAuth renewal reminder
        end
    end

    loop Weekly at configured day/time
        JQ->>Jobs: weekly_summary_job
        Jobs->>GH: get_health_range_summary (7-day range)
        GH-->>Jobs: WeeklyHealthSummary
        Jobs->>Coach: generate_weekly_summary_text (preloaded_summary, 1 tool-free call)
        Coach-->>Jobs: Summary text
        Jobs-->>User: Weekly Coach Summary message
    end
```

---

## 4. Data Model & Privacy Lifecycle

### 4.1 SQLite Schema (`WAL` Mode)

```mermaid
erDiagram
    oauth_tokens {
        INTEGER id PK "Singleton row (id = 1)"
        TEXT access_token "Fernet-encrypted when key set"
        TEXT refresh_token "Fernet-encrypted when key set"
        TEXT expires_at "UTC ISO timestamp"
        TEXT refresh_issued_at "Tracks 7-day Testing expiry"
        TEXT scope "Granted OAuth scopes"
        INTEGER expiry_alert_sent "0 or 1"
        TEXT updated_at "UTC ISO timestamp"
    }

    oauth_states {
        TEXT state PK "Single-use anti-CSRF token"
        TEXT expires_at "15-minute TTL"
    }

    meal_drafts {
        INTEGER id PK
        INTEGER telegram_user_id
        INTEGER chat_id
        INTEGER preview_message_id
        TEXT status "active | saved | cancelled | expired"
        TEXT granularity_mode "separated | grouped"
        TEXT draft_json "Serialized MealAnalysisResult"
        TEXT message_history_json "Cleared upon expiry"
        TEXT media_paths_json "JSON list of cached paths"
        TEXT created_at
        TEXT updated_at
        TEXT expires_at
    }

    logged_entries {
        INTEGER id PK
        INTEGER draft_id FK "Nullable ref to meal_drafts"
        INTEGER telegram_user_id
        TEXT data_type "nutrition-log | hydration-log"
        TEXT resource_names_json "Google Health resource IDs"
        TEXT summary_text
        INTEGER undone "0 or 1"
        TEXT created_at
    }

    user_profile {
        INTEGER telegram_user_id PK
        TEXT goal
        TEXT dietary_preferences
        TEXT restrictions
        TEXT notes
        TEXT updated_at
    }

    coach_messages {
        INTEGER telegram_user_id PK
        TEXT messages_json "Sanitized ModelMessage window"
        TEXT updated_at
    }

    meal_drafts ||--o{ logged_entries : "creates"
```

### 4.2 Privacy & Retention Lifecycle

- **Ephemeral Photos (`media_cache_dir`):** Incoming photos are resized to JPEG (`<= 1280px`) and stored temporarily under `MEDIA_CACHE_DIR`. They are deleted immediately when a draft is saved or cancelled, or within 5 minutes of draft expiration (`DRAFT_TTL_MINUTES`, default 30 min) by `cleanup_stale_media_job`.
- **Expired Draft History (`message_history_json`):** When `expire_and_collect_stale_media()` marks a draft as `expired`, it clears `message_history_json` to `NULL` so base64-encoded image payloads are not retained in SQLite.
- **Stripped Voice Audio & Pre-Injected Snapshots (`coach_messages`):** Before persisting Coach conversation history, `sanitize_history_for_storage()` replaces binary `BinaryContent` audio parts and pre-injected `HEALTH_SNAPSHOT_PREFIX` / `PROFILE_CONTEXT_PREFIX` parts with lightweight text placeholders, keeping `coach_messages` compact and free of raw audio blobs or stale snapshots.
- **Encrypted OAuth Tokens:** When `TOKEN_ENCRYPTION_KEY` is configured, `oauth_tokens.access_token` and `oauth_tokens.refresh_token` are encrypted using `cryptography.fernet.Fernet` and stored with a `fernet:` prefix.

---

## 5. Module Map & Design Patterns

| Module | Responsibility |
| --- | --- |
| `app/i18n/` | `service.py` (`I18nService`, atomic persistence, `.format()` + Telegram HTML validation), `translator.py` (`OnboardingParseResult`, `TranslatedCatalogs`), and English base `templates/*.json`. |
| `app/main.py` | Application bootstrap: validates core Telegram config and configured AI models (`validate_configured_models`), loads `I18nService`, initializes `Database`, `GoogleHealthClient`, FastAPI OAuth server, Telegram `Application` (with group `-1` gate), and startup locale regeneration task. |
| `app/config.py` | Pydantic `BaseSettings` validation (`extra="ignore"`, `hide_input_in_errors=True`), single-source-of-truth `Annotated` LLM provider fields (`SecretStr` with `repr=False` for API keys, plain `str` for endpoint URLs) discovered via `model_fields` metadata and exposed via `provider_env` / `provider_env_keys()`, 3-tier model fields (`llm_fast_model`, `llm_model`, `llm_coach_model`, `llm_fallback_models`) with automatic trimming, non-empty `llm_model` validation, and `llm_model` fallback inheritance for empty optional tiers, i18n directory paths, and `@lru_cache` singleton `get_settings()`. |
| `app/db.py` | Async SQLite repository (`Database`), WAL mode, Fernet encryption/decryption, draft lifecycle, and token/profile persistence. |
| `app/oauth_server.py` | Local FastAPI server (`/healthz`, `/oauth/start`, `/oauth/callback`) with anti-CSRF state, HTML escaping, security headers, and the 5 Google Health OAuth scopes. |
| `app/ai/factory.py` | `ModelRole` (`FAST`, `DEFAULT`, `COACH`) tier routing, `ensure_provider_env()`, `build_model()`, `validate_configured_models()`, and ordered deduplicated `FallbackModel` assembly. |
| `app/ai/errors.py` | Transient vs. permanent AI exception classifier (`classify_ai_error`, `AIErrorAction`, `AIErrorKind`) with recursive `FallbackExceptionGroup` unwrapping and concise 1-line log summaries. |
| `app/ai/router.py` | `IntentRoute` classifier for free-form text and voice messages. |
| `app/ai/analyzer.py` | Multimodal meal analysis & refinement (`analyze_new_meal`, `refine_meal`), `format_meal_coach_context()` single-call `coach_tip` injection, and Pillow EXIF/resize optimization. |
| `app/ai/coach.py` | Conversational Health Coach (`run_coach_chat` with pre-injected profile/today snapshot, single-request tool-free `generate_weekly_summary_text`), history trimming, and snapshot/audio sanitization. |
| `app/ai/prompts.py` | Dynamic prompt builders (`build_analyzer_system_prompt`, `build_coach_system_prompt`) with explicit system boundary guards and language injection. |
| `app/barcode.py` | Local EAN/UPC decoding with `zxing-cpp` + Pillow, async Open Food Facts API v2 adapter, deterministic `MealAnalysisResult` builder, and text-only reference formatter for consumption scaling. |
| `app/google_health/client.py` | Async `httpx2` client with automatic OAuth token refresh, 401 retry, `:batchDelete`, `reconcile` (25-cap & optional AIP-160 filter), and `dailyRollup` (auto `nextPageToken` pagination). |
| `app/google_health/queries.py` | Parallel `asyncio.gather` aggregation across nutrition (incl. micros & meal items), hydration, total/active calories, net balance, steps, Active Zone Minutes, sedentary time, sleep, workouts, and optional `.health_metrics_and_measurements.readonly` body/recovery metrics with graceful `403` degradation. |
| `app/telegram/` | `onboarding.py` (group `-1` onboarding & regen gate), `handlers.py` (deterministic `/today` & `/profile`, commands & media intake), `callbacks.py` (save + deterministic today's totals, toggle, cancel, undo, retry controls + rollback), `retry_queue.py` (in-memory multi-user-ready `RetryQueueService`), `formatters.py` (HTML meal preview + `coach_tip`, adaptive `/today` summary, post-save totals, & profile), and `jobs.py` (scheduled tasks). |

### Design Patterns Applied

1. **Factory (`app/ai/factory.py`, `app/oauth_server.py`):** `build_model(settings, role=...)` maps `ModelRole.FAST`, `ModelRole.DEFAULT`, or `ModelRole.COACH` to its normalized `Settings` primary `<provider>:<model>` (already resolved to `llm_model` by `Settings` when tier-specific overrides are empty) and constructs either a single model string or an ordered deduplicated `FallbackModel` chain; `validate_configured_models()` performs startup fail-fast checks via `infer_model()` before Telegram polling begins; `create_oauth_app()` builds an isolated FastAPI instance with injected `Settings` and `Database`. *Why:* decouples agent/server construction from configuration parsing, catches missing keys or SDKs at boot, and simplifies test mocking.
2. **Dependency Injection (`CoachDeps`, `application.bot_data`):** `CoachDeps` is passed via Pydantic AI `RunContext[CoachDeps]` to every Coach tool, while Telegram handlers retrieve `settings`, `db`, and `gh_client` from `context.bot_data`. *Why:* avoids module-level global state and enables clean unit testing with fake clients and temporary SQLite databases.
3. **Repository (`Database` in `app/db.py`):** Centralizes all SQL queries, `PRAGMA journal_mode=WAL`, foreign keys, and Fernet encryption/decryption behind typed async methods and dataclasses. *Why:* keeps SQL and encryption details out of Telegram and AI layers.
4. **Strategy / Fallback (`ModelRole`, `FallbackModel`, & `IntentRoute`):** Agents select a `ModelRole` tier (`FAST` for intent routing, onboarding parsing, and catalog translation; `DEFAULT` for meal analysis/refinement with contextual `coach_tip`; `COACH` for chat Q&A and single-request tool-free `/summary`) while `FallbackModel` transparently retries ordered fallback models on quota/rate-limit/API errors; `classify_intent()` routes ambiguous messages to the appropriate downstream strategy (`log_entry`, `profile_update`, or `coach_chat`). *Why:* optimizes Free Tier quota usage across task complexity, preserves reliability, and keeps each AI agent focused on a single responsibility.
5. **Draft State Machine (`meal_drafts`):** Drafts transition strictly through `active` → `saved` | `cancelled` | `expired`, with `granularity_mode` (`separated` | `grouped`) controlling how multi-item meals are written to Google Health. *Why:* ensures user confirmation before any external write and supports iterative refinement without duplicating entries.
6. **Adapter (`app/barcode.py`):** Isolates `zxing-cpp` local image decoding and Open Food Facts API v2 JSON normalization (`BarcodeProduct` / `BarcodeLookupResult`) from Telegram handlers and Pydantic AI agents, converting external product payloads directly into `MealAnalysisResult` or text-only LLM reference context. *Why:* keeps the `/barcode` workflow stateless, zero-LLM for image decoding, and decoupled from external API schema quirks.
7. **Policy Classifier & Closure-Based Retry Queue (`app/ai/errors.py`, `app/telegram/retry_queue.py`):** `classify_ai_error()` flattens `FallbackExceptionGroup` into `AUTO_RETRY` (`503`/rate-limit/`5xx`/timeout), `MANUAL_RETRY` (`ModelQuotaExceededError`), or `NONE` (permanent failures). `RetryQueueService` wraps any async handler/job closure via `run_with_retry()`, schedules progressive backoff (`2m → 5m → 15m → 30m → 60m` with `±10%` jitter) via `JobQueue.run_once()`, stays 100% decoupled from AI/DB/Google Health modules, and isolates concurrency with per-user `asyncio.Lock` and a global `asyncio.Semaphore(3)`. *Why:* avoids duplicating business workflows or adding premature SQLite schema churn while keeping the queue multi-user ready.

---

## 6. Security Architecture & Trust Boundaries

- **Telegram Allowlist Boundary:** Every handler and callback verifies `effective_user.id == settings.allowed_telegram_user_id` before processing or reading state.
- **Network Boundary (Loopback + Tailscale):** `docker-compose.yml` publishes port `8080` strictly to `127.0.0.1:8080`. External OAuth callbacks reach the container only through **Tailscale Serve** (private tailnet HTTPS) or an authenticated SSH tunnel.
- **Hardened Non-Root Container:** The Docker image runs as unprivileged `USER appuser` (`10001:10001`) with read-only application code and `.venv` (owned by `root`), writable ownership limited to `/app/data` (`health-coach-data` named volume) and `/app/locales`, `cap_drop: [ALL]`, and `security_opt: [no-new-privileges:true]`.
- **Secret Handling (`SecretStr`, `provider_env`, & Log Redaction):** Sensitive core credentials (`telegram_bot_token`, `google_client_secret`, `token_encryption_key`) and LLM provider API keys (`gemini_api_key`, `google_api_key`, `openai_api_key`, `anthropic_api_key`, `openrouter_api_key`, `groq_api_key`, `mistral_api_key`, `deepseek_api_key`) use Pydantic `SecretStr` with `repr=False`, whereas non-secret endpoint URLs (`openai_base_url`, `ollama_base_url`) remain plain `str` for easy inspection; all provider-env fields are discovered dynamically from `Settings.model_fields` metadata and exposed as `SecretStr` values via `Settings.provider_env`. `Settings.model_config` enables `hide_input_in_errors=True` so `ValidationError` never echoes raw `.env` secrets in `input_value`. At runtime, `ensure_provider_env()` exports `provider_env` using `os.environ.setdefault()` without overwriting Docker/host environment variables. `httpx` and `httpcore` loggers are set to `WARNING` so Telegram Bot API URLs containing the bot token are never logged.
- **XSS Escaping & HTTP Security Headers:** `/oauth/callback` escapes query parameters (such as `error`) with `html.escape()` and returns `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`.
- **Path-Traversal Guard:** `_cleanup_media_files()` resolves every path and refuses to delete any file outside `settings.media_cache_dir`.
- **Sanitized Error Reporting:** User-facing Telegram error messages omit raw HTTP bodies, stack traces, and token details; full diagnostics remain in container logs only.

---

## 7. Architecture Decision Records (ADRs)

### ADR-01: Telegram Long Polling vs. Webhooks
- **Decision:** Use `python-telegram-bot` outbound *long polling*.
- **Rationale:** Webhooks require a publicly reachable HTTPS endpoint and inbound firewall rules. Long polling requires zero open ports and works behind NAT and private VPS firewalls.
- **Trade-off:** Slightly higher idle network keepalive traffic, negligible for a single-user bot.

### ADR-02: Tailscale Serve / Loopback OAuth vs. Public Reverse Proxy
- **Decision:** Bind FastAPI OAuth to `127.0.0.1:8080` and expose it privately via Tailscale Serve (or SSH tunnel).
- **Rationale:** Google OAuth 2.0 requires an HTTPS redirect URI for non-localhost callbacks. Tailscale Serve provides automatic valid TLS certificates restricted to the user's private tailnet, avoiding public exposure of the OAuth callback endpoint.
- **Trade-off:** The user's device must have Tailscale active during `/auth` (or use `/authcode` as a manual fallback).

### ADR-03: SQLite (`WAL` Mode) + Fernet Encryption vs. External Database
- **Decision:** Use embedded SQLite with `aiosqlite`, `PRAGMA journal_mode=WAL`, and optional Fernet encryption for OAuth tokens.
- **Rationale:** A single-user assistant needs zero separate database containers, zero DB credential management, and trivial backups (a single `health-coach-data` Docker volume). WAL mode prevents lock contention between background jobs and interactive handlers.
- **Trade-off:** Not intended for horizontal multi-instance scaling.

### ADR-04: `pydantic-ai-slim` Multi-Provider Extras & 100% Pydantic Config (Zero `python-dotenv`)
- **Decision:** Orchestrate all LLM calls through `pydantic-ai-slim[google,openai,anthropic,openrouter,groq,mistral]` with `FallbackModel`, and load all `.env` provider variables purely through explicit `SecretStr` / `str` provider fields annotated with metadata in Pydantic `Settings` (`extra="ignore"` + `provider_env` property) without `python-dotenv`.
- **Rationale:** Installing `pydantic-ai-slim` with explicit provider extras bundles lightweight HTTP clients (`google-genai`, `openai`, `anthropic`, `groq`, `mistralai`) while keeping the Docker image slim (avoiding heavy optional dependencies such as OpenTelemetry/Logfire or unused frameworks). The `openai` extra also covers OpenAI-compatible endpoints including `ollama:` and `deepseek:` (`OPENAI_BASE_URL` / `OLLAMA_BASE_URL`), while native `Settings` `.env` parsing avoids extra runtime coupling to `python-dotenv`.
- **Trade-off:** Minor abstraction overhead compared to calling a single vendor SDK directly; adding new provider ecosystems beyond the installed extras requires adding the matching `pydantic-ai-slim[...]` extra and rebuilding, and supporting additional provider environment variables in local `.env` runs requires declaring an annotated field in `Settings`.

### ADR-05: Onboarding-Driven Internationalization & Modular LLM-Translated JSON Catalogs
- **Decision:** Use a blocking English onboarding gate (handler group `-1`) on first interaction instead of static `.env` locale variables or runtime UI translation to capture language and `ZoneInfo` timezone in natural language, translate 3 separated structural catalogs (`buttons.json`, `commands.json`, `messages.json`) in a single structured LLM call (skipping LLM for English `en*`), persist `config.json` in `/app/data/i18n/` (the `health-coach-data` volume) while keeping generated locales in `/app/locales/` (regenerated non-blockingly after container rebuilds with retry notifications), and render both `/profile` and `/today` deterministically in localized escaped Telegram HTML (`0` LLM calls).
- **Rationale:** Gives self-hosted users zero-config multilingual onboarding, eliminates hardcoded user-facing strings and Google Health enum translation tables, keeps `/profile` and `/today` instant with zero AI token spend, and guarantees clean catalog regeneration across upgrades without blocking Docker's `/healthz` check.
- **Trade-off:** Reconfiguring language or timezone requires deleting `data/i18n/config.json` and restarting, and all `/today` template labels live in `messages.json` rather than free-form AI prose.

### ADR-06: 3-Tier `ModelRole` Routing & Ordered `FallbackModel` Chain
- **Decision:** Partition all agents across three logical tiers via `ModelRole(StrEnum)` (`FAST`, `DEFAULT`, `COACH`), inherit `llm_model` whenever `llm_fast_model` or `llm_coach_model` is empty, validate every unique configured model at startup (`validate_configured_models()` using `infer_model()`), and assemble an ordered deduplicated `FallbackModel` chain from `llm_fallback_models` without hidden provider filtering.
- **Rationale:** Routes high-frequency lightweight tasks (`FAST`: intent router, onboarding parser, and catalog translation) to fast/cheap models, reserves `DEFAULT` for multimodal meal analysis (with zero-extra-call `coach_tip`), and dedicates `COACH` to tool-calling Q&A (pre-seeded with today's snapshot) and single-request weekly summaries—conserving Free Tier quotas while failing fast at boot if credentials or provider SDKs are misconfigured.
- **Trade-off:** Operators mixing providers in `LLM_FALLBACK_MODELS` must ensure fallback models support the required capabilities (structured output, tool calling, vision, or native audio) for the workflows where those agents run.
