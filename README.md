# Mini Health Coach (`health-coach-bot`)

A private, single-user personal health assistant on **Telegram**, integrated with the **Google Health API v4** and built with **Pydantic AI** (provider-agnostic LLM orchestration). Designed to log meals and hydration from photos, voice notes, or text, and to answer questions using your real nutrition, hydration, activity, and sleep data.

## Highlights

- **Multimodal Meal & Hydration Logging:** Send a meal or nutrition-label photo, voice message, or text description to estimate calories, macronutrients, and hydration. Photos are automatically EXIF-normalized and resized (`1280px` max side) to reduce token usage.
- **Stateless Barcode Lookup (`/barcode`):** Send `/barcode` with a product barcode photo (or uncompressed image document) to decode EAN/UPC locally via `zxing-cpp` + `Pillow` (zero image tokens sent to the LLM) and fetch official nutrition facts from **Open Food Facts API v2**. Optionally include how much you consumed so the LLM scales only the official numbers.
- **Interactive Preview & Conversational Refinement:** Every AI-parsed entry creates a draft with inline buttons (**Save to Google Health**, **Toggle Split/Merge**, **Cancel**) and supports follow-up text or voice refinements (portions, ingredients, timestamp, meal type).
- **Atomic Rollback & Post-Save Undo:** If a multi-entry save partially fails, already-created Google Health records are automatically rolled back via `:batchDelete`. Saved entries also include an inline **Undo** button.
- **Data-Backed Health Coach:** Ask questions about your nutrition, hydration, steps, active energy, workouts, and sleep. The Coach queries Google Health API v4 in parallel and maintains a sanitized short-term conversation window in SQLite alongside an optional user profile (`/profile`).
- **Zero-Config Internationalization via Onboarding:** On your first Telegram interaction, a one-time English onboarding flow interprets your preferred language and city/timezone in natural language, translates the bot's UI catalogs (`buttons.json`, `commands.json`, `messages.json`) in a single structured LLM call (skipping translation when English is chosen), and registers localized `/` command descriptions automatically.
- **Deterministic `/profile` & AI-Formatted `/today`:** `/profile` renders instantaneously with zero AI calls (showing your read-only language and timezone alongside your goals and restrictions), while `/today` formats your Google Health summary naturally in your active language using `FallbackModel` for `429` resilience.
- **Proactive Background Jobs:** Periodic cleanup of expired drafts and cached media, 6th-day OAuth renewal reminders for Google Cloud *Testing* mode, and scheduled weekly health summaries.
- **Privacy & Zero Public Ports:** Restricted to a single `ALLOWED_TELEGRAM_USER_ID`, uses Telegram *long polling*, binds the OAuth callback server to `127.0.0.1:8080` (exposed privately via Tailscale Serve or SSH tunnel), and supports Fernet encryption at rest for OAuth refresh tokens.

## Tech Stack

| Layer | Technology |
| --- | --- |
| **Runtime** | Python 3.12+, `uv`, Docker & Docker Compose |
| **Bot Interface** | `python-telegram-bot` (long polling + `JobQueue`) |
| **AI Orchestration** | `pydantic-ai-slim` (multi-provider clients, 3-tier `ModelRole` routing, `FallbackModel`, structured outputs, async tools) |
| **OAuth Server** | FastAPI + Uvicorn (bound to loopback `127.0.0.1:8080`) |
| **HTTP Client** | `httpx2` (async Google Health API v4, OAuth2, & Open Food Facts API v2 client) |
| **Persistence & Security** | SQLite (WAL mode via `aiosqlite`), `cryptography` (Fernet), Pydantic `SecretStr` |
| **Image & Barcode** | Pillow (EXIF transpose & JPEG optimization), `zxing-cpp` (local EAN/UPC decoding) |

## Telegram Commands

| Command | Description | AI Consumed |
| --- | --- | --- |
| `/start` | Display welcome message and available commands | No |
| `/barcode` | Decode a product barcode photo locally and fetch nutrition facts from Open Food Facts | Optional (only if consumption text is provided) |
| `/auth` | Generate Google Health OAuth 2.0 authorization links | No |
| `/authcode <code>` | Exchange a manual OAuth authorization code (headless fallback) | No |
| `/today` | Show today's AI-formatted nutrition, hydration, steps, active energy, sleep, and exercise summary | Yes |
| `/summary` | Generate an on-demand 7-day Coach health summary | Yes |
| `/profile` | View or clear your goal, dietary preferences, restrictions, and read-only language/timezone | No |

## Required Model Capabilities

Because Mini Health Coach is provider-agnostic, you can pair any supported provider (`google:`, `openai:`, `anthropic:`, `openrouter:`, `groq:`, `mistral:`, `ollama:`) with the `FAST`, `DEFAULT`, and `COACH` tiers. However, each tier relies on specific model capabilities depending on which Telegram features you use:

| Capability | Used By (Tiers & Agents) | Requirement | Notes |
| --- | --- | --- | --- |
| **Structured Output** | `FAST` (`IntentRoute`, `OnboardingParseResult`, `TranslatedCatalogs`), `DEFAULT` (`MealAnalysisResult`) | **Required** | Needed for intent routing, meal parsing/refinement, and onboarding UI translation. |
| **Tool Calling** | `COACH` (`fetch_daily_health_data`, `fetch_range_health_data`, `get_user_profile_context`, `update_user_profile_context`) | **Required** | Needed for `/summary`, Coach Q&A, and reading/updating your profile context. |
| **Vision (`image/jpeg`)** | `DEFAULT` (`analyze_new_meal`) | **Required for meal photos** | Incoming Telegram photos are EXIF-normalized and resized (`<= 1280px` JPEG) before analysis. |
| **Native Audio (`audio/ogg`)** | `FAST` (intent router), `DEFAULT` (meal analyzer/refiner), `COACH` (voice chat) | **Required for voice notes** | Telegram voice/audio notes are forwarded natively as `audio/ogg` without a separate transcription step. |

> **Multimodal Importance & Safe Failure Behavior:**
> - **Multimodal workflows:** Meal photo logging and native `.ogg` voice notes are core workflows. If you choose a text-only model (for example, certain Groq or local Ollama models) for a tier that receives photos or voice notes, the provider API will reject the binary media input.
> - **Startup fail-fast:** At boot, `validate_configured_models()` verifies that every configured `<provider>:<model>` identifier has an installed SDK extra and valid provider credentials/URLs, exiting immediately with a clear diagnostic before polling Telegram.
> - **Runtime safety & automatic retry queue:** Permanent errors (such as unsupported modalities or invalid credentials) clean up temporary cached photos, avoid corrupt drafts, and reply with a localized error message. Transient provider outages (`503 UNAVAILABLE`, `429` rate limits, `5xx`, or timeouts) alert the user once with **Try again now** / **Cancel retry** buttons and automatically retry in the background (`2m → 5m → 15m → 30m → 60m`), replying to the original message as soon as the AI recovers; quota exhaustion pauses auto-retries and keeps a manual retry button available for 24h.

## Quick Start

1. **Clone the repository and configure environment variables:**
   ```bash
   git clone https://github.com/frbelotto/health-coach-bot.git
   cd health-coach-bot
   cp .env.example .env
   ```

2. **Edit `.env`** with your credentials:
   - `TELEGRAM_BOT_TOKEN` and `ALLOWED_TELEGRAM_USER_ID`
   - Your chosen LLM provider key or base URL (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`, `GROQ_API_KEY`, `MISTRAL_API_KEY`, or `OLLAMA_BASE_URL`) and model tiers (`LLM_MODEL`, `LLM_FAST_MODEL`, `LLM_COACH_MODEL`, `LLM_FALLBACK_MODELS`)
   - `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and `GOOGLE_REDIRECT_URI`
   - `TOKEN_ENCRYPTION_KEY` (recommended Fernet key for encrypting stored refresh tokens)

3. **Start the container:**
   ```bash
   docker compose up -d --build
   ```

4. **Verify health and authorize Google Health:**
   ```bash
   curl http://127.0.0.1:8080/healthz
   ```
   Open your bot on Telegram, send any first message (e.g., `/start`) to complete the one-time language & timezone onboarding, and run `/auth` to connect your Google account.

## Documentation

- **[Setup Guide](docs/SETUP_GUIDE.md)** — Step-by-step VPS, Tailscale Serve, Google Cloud OAuth 2.0, and Docker deployment instructions.
- **[Architecture](docs/ARCHITECTURE.md)** — System context, functional sequence diagrams, SQLite data model, design patterns, security boundaries, and ADRs.
- **[Security Policy](SECURITY.md)** — Vulnerability reporting and security architecture overview.
- **[License](LICENSE)** — PolyForm Noncommercial License 1.0.0.

## License

This project is licensed under the **[PolyForm Noncommercial License 1.0.0](LICENSE)** — free for personal, educational, research, and other non-commercial uses.

Commercial use is not permitted under this license and requires prior written authorization from the author. For commercial licensing inquiries, please contact the author via GitHub.
