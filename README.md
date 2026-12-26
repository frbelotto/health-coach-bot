# Mini Health Coach (`health-coach-bot`)

A private, **invite-only multi-user BYOK** (Bring Your Own Key) health assistant on **Telegram**, integrated with the **Google Health API v4** and built with **Pydantic AI**. Designed for small private groups (up to 100 users) to log meals and hydration from photos, voice notes, or text, and to answer questions using each user's isolated nutrition, hydration, activity, sleep, body composition, and recovery data.

## Highlights

- **Invite-Only Multi-User Access (Up to 100 Users):** Only `ADMIN_TELEGRAM_USER_ID` starts registered. The admin creates single-use invite links accompanied by a ready-to-forward localized onboarding guide message via `/invite [--lang <locale>] [--no-guide] [label]`, inspects active capacity (`X/100`) via `/users`, and can revoke & purge any member via `/revoke <telegram_user_id>`.
- **BYOK Multi-Provider AI (`/llm`):** Each user brings their own API key from an SSRF-safe allowlist (`google`, `openai`, `anthropic`, `openrouter`, `groq`, `mistral`). Keys are validated lightly on save, immediately deleted from Telegram chat history, encrypted with Fernet in SQLite, and injected explicitly per request without mutating `os.environ`.
- **3-Step Per-User Onboarding & Ephemeral Shared Locales:** New users complete (1) `/llm` BYOK key setup (0 LLM calls), (2) natural-language language & `ZoneInfo` timezone setup (followed by an optional, non-blocking Coach Style picker), and (3) `/auth` Google Health connection. Translated UI catalogs live in an ephemeral `/app/locales` cache and regenerate lazily on demand per language.
- **1-Tap Google Health OAuth via Tailscale Funnel:** `/auth` gates on an explicit Privacy & Non-Medical Notice, then generates a 1-tap Google OAuth link bound to the user's Telegram ID. On callback, the bot verifies [`users.getIdentity`](https://developers.google.com/health/reference/rest/v4/users/getIdentity) to detect `ACCOUNT_NOT_LINKED` before persisting tokens.
- **Multimodal Meal & Hydration Logging + Contextual Tips:** Meal photos are EXIF-normalized and resized (`<= 1280px` JPEG) in memory (zero `.jpg` files written to disk). Meal analysis injects the user's `/profile`, today's Google Health snapshot, active Coach Style, and optional 7-day nutrition/tip memory into a single LLM call for a localized `coach_tip` (and optional HENI life-impact estimate).
- **Stateless Barcode Lookup (`/barcode`):** Decodes EAN/UPC locally via `zxing-cpp` + `Pillow` (0 image tokens) and queries Open Food Facts API v2 (0 LLM calls unless consumption scaling text is provided).
- **Interactive Preview, Atomic Rollback & Bounded Undo:** Drafts support inline **Save**, **Split/Merge**, **Cancel**, text/voice refinement, `:batchDelete` rollback on partial save failures, post-save totals, and **Undo** (configurable via `UNDO_RETENTION_DAYS`, default `7`, with truthful expiration feedback). Finalized/expired drafts, stale undo entries, old invite tokens, and expired OAuth states are purged automatically every 5 minutes in SQLite, while container logs are capped at `30 MB`.
- **Personalized Coach Styles, 7-Day Memory, HENI & Strategy (`/profile`):** Users view **Your Profile** (`Goal`, `Preferences`, `Restrictions`, `Routine & Training`, `Active Plan`, `Notes`), choose **Coach Style** (5 curated personas + encrypted Custom mode, opt-in **7-Day Meal & Tip Memory**, and opt-in **HENI Life Impact**), and trigger an on-demand 30-day **Strategy & Plan** reality check.
- **Customizable Weekly Summary & Data Autonomy:** Users customize their weekly summary ON/OFF toggle, weekday, and `HH:MM` time in `/profile` (in their own `ZoneInfo`), disconnect Google Health via `/disconnect`, or permanently erase their data via `/delete_data`.
- **Manual Admin `/announce` with Business Hours & Anti-Spam:** Admins can preview, confirm, and broadcast per-locale translated operational notices via `/announce` (delivering immediately during `09:00–18:00` local time, queueing off-hours users in SQLite for `09:00` local, and enforcing a 24h per-user anti-spam cooldown).
- **Observability, `/stats` & `/feedback`:** Metadata-only SQLite telemetry powers the admin `/stats [7d|30d]` dashboard (onboarding funnel, DAU/WAU/MAU, p50/p95 latencies, token averages, retry/fallback rates, and runtime health), paired with rate-limited startup/critical Telegram alerts, opt-in Pydantic Logfire (`LOGFIRE_TOKEN`, zero content/binary export, OAuth `code`/`state` scrubbing), and a user `/feedback` command delivering an explicit-confirmation summary plus RAM-only redacted `.json` diagnostics.

## Tech Stack

| Layer | Technology |
| --- | --- |
| **Runtime** | Python 3.15+, `uv`, Docker & Docker Compose |
| **Bot Interface** | `python-telegram-bot` (long polling + `JobQueue` + `BotCommandScopeChat`) |
| **AI Orchestration** | `pydantic-ai-slim` (per-request explicit BYOK clients, 3-tier `ModelRole` routing, `FallbackModel`) |
| **OAuth Server** | FastAPI + Uvicorn (bound to `127.0.0.1:8080`, `/oauth/callback` exposed via Tailscale Funnel) |
| **HTTP Client** | `httpx2` (tenant-scoped Google Health API v4, OAuth2, & Open Food Facts API v2 client) |
| **Persistence & Security** | SQLite (WAL mode, `ON DELETE CASCADE`, `PRAGMA secure_delete=ON`, mandatory column-level Fernet encryption via `TOKEN_ENCRYPTION_KEY`) |
| **Observability** | Metadata-only `telemetry_events` (SQLite), RAM-only per-user diagnostic ring buffers (`app/observability/`), proactive admin alerts, opt-in Pydantic Logfire (`LOGFIRE_TOKEN`) |
| **Image & Barcode** | Pillow (EXIF transpose & JPEG optimization), `zxing-cpp` (local EAN/UPC decoding) |

## Telegram Commands

| Command | Scope | Description | AI Consumed |
| --- | --- | --- | --- |
| `/start` | All users | Redeem invite deep-link or display welcome & connection status | No |
| `/barcode` | All users | Decode product barcode locally and query Open Food Facts | Optional (only with consumption text) |
| `/today` | All users | Deterministic daily nutrition, hydration, activity, sleep, workouts & body summary | No |
| `/summary` | All users | On-demand 7-day Coach health summary (single tool-free request) | Yes |
| `/profile` | All users | View Your Profile, Coach Style, Strategy & Plan, weekly schedule, & `/llm` | No (Strategy uses 1 Coach call on tap) |
| `/cancel` | All users (direct command, not in `/` menu) | Cancel an active setup or capture flow (custom persona, weekly time, `/barcode`, `/llm`, locale reconfiguration, `/feedback`, or `/announce`) | No |
| `/feedback [message]` | All users (also during onboarding) | Report a bug or suggestion with explicit 2-button confirmation and RAM-only redacted diagnostic `.json` attachment | No |
| `/llm` | All users | Configure, customize tiers, or remove your BYOK AI provider & API key | No |
| `/auth` | All users | Accept privacy notice and generate a 1-tap Google Health OAuth link | No |
| `/disconnect` | All users | Revoke and delete your Google Health OAuth tokens | No |
| `/delete_data` | All users | Permanently delete all your data (members are offboarded; admin keeps role) | No |
| `/invite [--lang <locale>] [--no-guide] [label]` | Admin only | Generate a single-use invite link plus forwardable localized onboarding guide message (enforces `MAX_USERS=100`) | Optional (lazy 1-time translation for new non-English locales) |
| `/users` | Admin only | List authorized users, roles, locales, and active capacity (`X/100`) | No |
| `/revoke <id>` | Admin only | Revoke a member, revoke their Google token, cancel retries, & purge all data | No |
| `/announce [text \| status]` | Admin only | Preview, confirm, and broadcast an operational notice (or inspect business-hours queue status) | Optional (1 call per target locale on send) |
| `/stats [7d \| 30d]` | Admin only | Inspect metadata-only telemetry dashboard (funnel, active users, feature usage, p50/p95 latencies, tokens, runtime health) | No |

## Required Model Capabilities (BYOK `/llm`)

When you connect an allowlisted provider (`google`, `openai`, `anthropic`, `openrouter`, `groq`, or `mistral`) via `/llm`, curated presets initialize `FAST`, `DEFAULT`, `COACH`, and `FALLBACKS` automatically (and can be customized per user):

| Capability | Used By (Tiers & Agents) | Requirement | Notes |
| --- | --- | --- | --- |
| **Structured Output** | `FAST` (`IntentRoute`, `OnboardingParseResult`, `TranslatedCatalogs`), `DEFAULT` (`MealAnalysisResult`) | **Required** | Needed for intent routing, meal parsing/refinement (including `coach_tip` & optional HENI), and lazy UI catalog translation (`translate_announcement_text` and `InviteGuideService` use plain-text `output_type=str`). |
| **Tool Calling** | `COACH` (`fetch_daily_health_data`, `fetch_range_health_data`, `get_user_profile_context`, `update_user_profile_context`) | **Required** | Needed for multi-day/historical Coach Q&A, 30-day Strategy & Plan (`run_strategy_reality_check`), and chat-driven `/profile` updates (including `routine_and_training` and `active_plan`; `/today` uses 0 AI calls and `/summary` runs tool-free in 1 call). |
| **Vision (`image/jpeg`)** | `DEFAULT` (`analyze_new_meal`) | **Required for meal photos** | Incoming meal photos are EXIF-normalized and resized (`<= 1280px` JPEG) in memory before analysis. |
| **Native Audio (`audio/ogg`)** | `FAST` (intent router), `DEFAULT` (meal analyzer/refiner), `COACH` (voice chat) | **Required for voice notes** | Telegram voice/audio notes are forwarded natively as `audio/ogg` without a separate transcription step (supported by Google Gemini presets; presets without native `audio/ogg` input cannot process voice notes directly). |

> **Runtime Resilience & Invalid-Key Handling:**
> - **Invalid keys (`401`/`403`):** Rejected immediately on `/llm` save and excluded from fallback/retries at runtime so users get a prompt to update their key.
> - **Transient outages (`503`, `429`, `5xx`, timeouts):** Requests are queued per user in memory and retried automatically (`2m → 5m → 15m → 30m → 60m`) with **Try again now** / **Cancel retry** inline controls; quota exhaustion pauses automatic retries while preserving a 24h manual retry button.

## Quick Start

1. **Clone the repository and configure environment variables:**
   ```bash
   git clone https://github.com/frbelotto/health-coach-bot.git
   cd health-coach-bot
   cp .env.example .env
   ```

2. **Generate a mandatory Fernet key and edit `.env`:**
   ```bash
   python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
   # Or, if cryptography is already installed locally:
   # python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
   Configure `TELEGRAM_BOT_TOKEN`, `ADMIN_TELEGRAM_USER_ID`, `TOKEN_ENCRYPTION_KEY`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and `GOOGLE_REDIRECT_URI`.

3. **Expose only the OAuth callback via Tailscale Funnel:**
   ```bash
   tailscale funnel --bg --set-path /oauth/callback http://127.0.0.1:8080/oauth/callback
   ```

4. **Start the container:**
   ```bash
   docker compose up -d --build
   ```

5. **Verify health and begin onboarding:**
   ```bash
   curl http://127.0.0.1:8080/healthz
   ```
   Send `/start` to your bot on Telegram to configure your `/llm` key, language/timezone, and `/auth` Google Health connection, then use `/invite` to onboard friends & family.

## Documentation

- **[User Guide](docs/USER_GUIDE.md)** — End-user manual covering invite onboarding, `/llm` BYOK setup, `/auth`, meal/barcode logging, `/today`, `/summary`, `/profile` (Coach Style personas, 7-Day Memory, HENI, Strategy & Plan, weekly scheduling), `/feedback`, `/disconnect`, and `/delete_data`.
- **[Setup & Deployment Guide](docs/SETUP_GUIDE.md)** — Step-by-step VPS, Tailscale Funnel, Google Cloud OAuth 2.0 (`In Production` <= 100 users), Docker Compose, admin operations (`/invite`, `/users`, `/revoke`, `/announce`, `/stats`), optional `LOGFIRE_TOKEN`, and backup/restore instructions.
- **[Staging & Auto-Deploy Guide](docs/STAGING_GUIDE.md)** — Isolated parallel VPS staging stack (`git worktree`, `docker-compose.staging.yml`), sanitized DB snapshots (`scripts/sync_staging_db.sh`), and optional `systemd` timer auto-deploy with Telegram notifications.
- **[Architecture](docs/ARCHITECTURE.md)** — Multi-tenant design, sequence diagrams, SQLite schema, security boundaries, and ADRs.
- **[Security Policy](SECURITY.md)** — Threat model, BYOK isolation controls, operator checklist, and vulnerability reporting.
- **[License](LICENSE)** — PolyForm Noncommercial License 1.0.0.

## License

This project is licensed under the **[PolyForm Noncommercial License 1.0.0](LICENSE)** — free for personal, educational, research, and other non-commercial uses.

Commercial use is not permitted under this license and requires prior written authorization from the author. For commercial licensing inquiries, please contact the author via GitHub.
