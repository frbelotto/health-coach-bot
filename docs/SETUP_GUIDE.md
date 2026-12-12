# Setup Guide — Mini Health Coach (Multi-User BYOK)

This guide covers deploying **Mini Health Coach** as a private, invite-only multi-user BYOK (Bring Your Own Key) service on a VPS using **Docker Compose**, **Tailscale Funnel**, and **Google Health API v4**.

---

## 1. Prerequisites

- A Linux VPS (e.g., Oracle Cloud Always Free ARM64/AMD64, Hetzner, or DigitalOcean) with **Docker** and **Docker Compose** installed.
- A **Tailscale** account with Funnel enabled on your tailnet (used to expose **only** `/oauth/callback` over HTTPS without opening public firewall ports).
- A **Telegram Bot** created via [@BotFather](https://t.me/BotFather) and your numeric Telegram ID from [@userinfobot](https://t.me/userinfobot).
- A **Google Cloud** project with **Google Health API v4** enabled.

---

## 2. Expose `/oauth/callback` with Tailscale Funnel

The FastAPI OAuth server binds strictly to `127.0.0.1:8080` on the host. Expose **only** the OAuth callback path via Tailscale Funnel (do not expose `/` or any other path):

```bash
tailscale funnel --bg --set-path /oauth/callback http://127.0.0.1:8080/oauth/callback
tailscale funnel status
```

Your callback URL will look like:
```text
https://<your-machine>.<your-tailnet>.ts.net/oauth/callback
```

> `/healthz` remains strictly local on `127.0.0.1:8080/healthz` for Docker healthchecks and local diagnostics.

---

## 3. Google Cloud OAuth 2.0 (Google Health API v4)

Official documentation:
- Setup guide: https://developers.google.com/health/setup
- Identity verification endpoint (`users.getIdentity`): https://developers.google.com/health/reference/rest/v4/users/getIdentity

1. **Enable the API:**
   - Open https://console.developers.google.com/apis/library/health.googleapis.com and enable **Google Health API**.
2. **Create OAuth 2.0 Credentials:**
   - Open https://console.developers.google.com/apis/credentials → **+ Create Credentials → OAuth client ID** → **Web application**.
   - Add your Tailscale Funnel URL under **Authorized redirect URIs**:
     `https://<your-machine>.<your-tailnet>.ts.net/oauth/callback`
   - Copy the **Client ID** and **Client Secret**.
3. **Consent Screen & User Cap (`In Production` vs `Testing`):**
   - For friends & family (up to **100 unverified users** without 7-day token expiry), publish the OAuth consent screen to **In Production** (External) and leave `OAUTH_TESTING_EXPIRY_ALERT=false` in `.env`.
   - If you keep the app in **Testing** mode, you must manually add each friend's Google account under *Test users* and tokens expire after 7 days (set `OAUTH_TESTING_EXPIRY_ALERT=true` to enable 6-day renewal reminders).
4. **Google Health Account Linking (`ACCOUNT_NOT_LINKED`):**
   - Each user's Google account must complete Google Health onboarding (or link in the Google Health app) before OAuth tokens are accepted.
   - During `/oauth/callback`, the bot automatically calls [`users.getIdentity`](https://developers.google.com/health/reference/rest/v4/users/getIdentity). If Google returns `400 ACCOUNT_NOT_LINKED`, the bot revokes the temporary token immediately, stores nothing, and sends the user the `redirect_uri` link to complete Google Health onboarding first.

---

## 4. Configure `.env`

```bash
git clone https://github.com/frbelotto/health-coach-bot.git
cd health-coach-bot
cp .env.example .env
chmod 600 .env
```

Generate a **mandatory** Fernet encryption key:

```bash
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Edit `.env` with:
- `TELEGRAM_BOT_TOKEN` — token from `@BotFather`
- `ADMIN_TELEGRAM_USER_ID` — your numeric Telegram ID (`@userinfobot`)
- `TOKEN_ENCRYPTION_KEY` — the generated Fernet key (required; startup fails fast if missing or invalid)
- `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI` — from Step 3 (`https://<your-machine>.<your-tailnet>.ts.net/oauth/callback`)
- Optional defaults: `MAX_USERS=100`, `INVITE_TTL_DAYS=7`, `OAUTH_TESTING_EXPIRY_ALERT=false`, `WEEKLY_SUMMARY_DAY_OF_WEEK=6`, `WEEKLY_SUMMARY_HOUR=20`, `WEEKLY_SUMMARY_MINUTE=0`.

> **BYOK Note:** No global LLM API keys are configured in `.env`. Each user brings their own API key in Telegram via `/llm` from the SSRF-safe allowlist (`google`, `openai`, `anthropic`, `openrouter`, `groq`, `mistral`).

---

## 5. Start with Docker Compose & Backups

```bash
docker compose up -d --build
docker compose logs -f
curl http://127.0.0.1:8080/healthz
```

### Backups (`health-coach-data` + `TOKEN_ENCRYPTION_KEY`)

Persistent state (`health_coach.db` and temporary `media_cache/`) lives in the Docker named volume `health-coach-data` mounted at `/app/data`. `/app/locales` is intentionally **ephemeral** inside the container and regenerates lazily on demand.

> **Important:** Back up **both** `TOKEN_ENCRYPTION_KEY` (from `.env`) and the `health-coach-data` volume. Without `TOKEN_ENCRYPTION_KEY`, encrypted OAuth tokens and BYOK keys in SQLite cannot be decrypted.

Example volume backup:

```bash
docker run --rm -v health-coach-data:/data -v "$(pwd)":/backup alpine \
  tar czf /backup/health-coach-data-$(date +%F).tar.gz -C /data .
```

---

## 6. First-Run Onboarding & User Management

1. **Admin Onboarding (3 Steps):**
   - Send `/start` to your bot on Telegram.
   - **Step 1 (`/llm`):** Pick an AI provider (e.g., Google Gemini Free Tier) and paste your API key. The bot immediately deletes your key message from chat, validates it, and stores it encrypted.
   - **Step 2 (Language & Timezone):** Reply in natural language (e.g., *"English, New York"* or *"Português do Brasil, São Paulo"*).
   - **Step 3 (`/auth`):** Accept the Privacy & Non-Medical Notice and tap **Authorize with Google** to complete 1-tap OAuth via Tailscale Funnel.
2. **Inviting Friends & Family (Admin):**
   - `/invite [label]` — generates a single-use 7-day deep-link (`t.me/<bot>?start=inv_<token>`), capped at `MAX_USERS=100`.
   - `/users` — lists registered users, locales, and active capacity (`X/100`).
   - `/revoke <telegram_user_id>` — removes a member, revokes their Google token, cancels retries, wipes media, clears `BotCommandScopeChat`, and cascade-deletes all SQLite rows.
3. **Self-Service Commands (All Users):**
   - `/profile` — view/clear Coach profile, toggle weekly summary ON/OFF, customize weekday & `HH:MM` time in your `ZoneInfo`, update language/timezone, or open `/llm`.
   - `/disconnect` — revoke and delete your Google Health OAuth tokens.
   - `/delete_data` — permanently delete all your data (members are offboarded and need a new `/invite` to return; the admin keeps `role='admin'`).
