# Mini Health Coach (`health-coach-bot`)

A private, single-user personal health assistant on **Telegram**, integrated with the **Google Health API v4** and built with **Pydantic AI** (provider-agnostic LLM orchestration). Designed to log meals and hydration from photos, voice notes, or text, and to answer questions using your real nutrition, hydration, activity, and sleep data.

## Highlights

- **Multimodal Meal & Hydration Logging:** Send a meal photo, voice message, or text description to estimate calories, macronutrients, and hydration. Photos are automatically EXIF-normalized and resized (`1280px` max side) to reduce token usage.
- **Interactive Preview & Conversational Refinement:** Every AI-parsed entry creates a draft with inline buttons (**Save to Google Health**, **Toggle Split/Merge**, **Cancel**) and supports follow-up text or voice refinements (portions, ingredients, timestamp, meal type).
- **Atomic Rollback & Post-Save Undo:** If a multi-entry save partially fails, already-created Google Health records are automatically rolled back via `:batchDelete`. Saved entries also include an inline **Undo** button.
- **Data-Backed Health Coach:** Ask questions about your nutrition, hydration, steps, active energy, workouts, and sleep. The Coach queries Google Health API v4 in parallel and maintains a sanitized short-term conversation window in SQLite alongside an optional user profile (`/profile`).
- **Quota-Saving Deterministic Commands:** `/today`, `/profile`, and `/language` execute directly without consuming AI tokens (`/profile` localizes and caches its output when a non-English language is active). Automatic model fallback (`FallbackModel`) handles rate limits (`429`) seamlessly.
- **Multilingual AI, English UI:** Bot commands, buttons, and system messages use clean English, while AI analysis, coaching, and `/profile` content adapt to your configured language (`BOT_LANGUAGE` or `/language`, e.g., `en-US`, `pt-BR`, `es-ES`).
- **Proactive Background Jobs:** Periodic cleanup of expired drafts and cached media, 6th-day OAuth renewal reminders for Google Cloud *Testing* mode, and scheduled weekly health summaries.
- **Privacy & Zero Public Ports:** Restricted to a single `ALLOWED_TELEGRAM_USER_ID`, uses Telegram *long polling*, binds the OAuth callback server to `127.0.0.1:8080` (exposed privately via Tailscale Serve or SSH tunnel), and supports Fernet encryption at rest for OAuth refresh tokens.

## Tech Stack

| Layer | Technology |
| --- | --- |
| **Runtime** | Python 3.12+, `uv`, Docker & Docker Compose |
| **Bot Interface** | `python-telegram-bot` (long polling + `JobQueue`) |
| **AI Orchestration** | `pydantic-ai` (`FallbackModel`, structured outputs, async tools) |
| **OAuth Server** | FastAPI + Uvicorn (bound to loopback `127.0.0.1:8080`) |
| **HTTP Client** | `httpx2` (async Google Health API v4 & OAuth2 client) |
| **Persistence & Security** | SQLite (WAL mode via `aiosqlite`), `cryptography` (Fernet), Pydantic `SecretStr` |
| **Image Processing** | Pillow (EXIF transpose & JPEG optimization) |

## Telegram Commands

| Command | Description | AI Consumed |
| --- | --- | --- |
| `/start` | Display welcome message and available commands | No |
| `/auth` | Generate Google Health OAuth 2.0 authorization links | No |
| `/authcode <code>` | Exchange a manual OAuth authorization code (headless fallback) | No |
| `/today` | Show today's nutrition, hydration, steps, active energy, and sleep summary | No |
| `/summary` | Generate an on-demand 7-day Coach health summary | Yes |
| `/profile` | View or clear your goal, dietary preferences, and restrictions (localized to your active language) | Cached |
| `/language [code]` | View or set your preferred AI language (translates stored profile fields if present) | No |

## Quick Start

1. **Clone the repository and configure environment variables:**
   ```bash
   git clone https://github.com/frbelotto/health-coach-bot.git
   cd health-coach-bot
   cp .env.example .env
   ```

2. **Edit `.env`** with your credentials:
   - `TELEGRAM_BOT_TOKEN` and `ALLOWED_TELEGRAM_USER_ID`
   - `GEMINI_API_KEY` (or another Pydantic AI-supported provider)
   - `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and `GOOGLE_REDIRECT_URI`
   - `TOKEN_ENCRYPTION_KEY` (recommended Fernet key for encrypting stored refresh tokens)
   - `BOT_LANGUAGE` (default AI response language, e.g., `en-US` or `pt-BR`)

3. **Start the container:**
   ```bash
   docker compose up -d --build
   ```

4. **Verify health and authorize Google Health:**
   ```bash
   curl http://127.0.0.1:8080/healthz
   ```
   Open your bot on Telegram, send `/start`, and run `/auth` to connect your Google account.

## Documentation

- **[Setup Guide](docs/SETUP_GUIDE.md)** — Step-by-step VPS, Tailscale Serve, Google Cloud OAuth 2.0, and Docker deployment instructions.
- **[Architecture](docs/ARCHITECTURE.md)** — System context, functional sequence diagrams, SQLite data model, design patterns, security boundaries, and ADRs.
- **[Security Policy](SECURITY.md)** — Vulnerability reporting and security architecture overview.
- **[License](LICENSE)** — Project licensing terms.
