# Setup & Deployment Guide — Mini Health Coach (VPS + Docker + Tailscale Funnel)

This guide covers provisioning, securing, deploying, and operating **Mini Health Coach** as a private, invite-only multi-user BYOK (Bring Your Own Key) platform (up to 100 users) on a Linux VPS.

> Looking for end-user instructions? See the **[User Guide](USER_GUIDE.md)**.

---

## 1. Deployment Architecture & Prerequisites

```text
Telegram Users (<=100) ──► Telegram Bot API ◄──(Long Polling)──┐
                                                               │
Users' Browsers ──► Tailscale Funnel (/oauth/callback only) ───┼─► Docker Container (appuser 10001)
                                                               │     • FastAPI (127.0.0.1:8080)
Google OAuth 2.0 & Health API v4 ◄─────────────────────────────┘     • SQLite WAL + Fernet
BYOK LLM Providers (Allowlist)  ◄────────────────────────────────────• Ephemeral /app/locales
```

### Prerequisites
- **Linux VPS** (Ubuntu 22.04/24.04 or Debian 12+, `x86_64` or `arm64`, e.g., Oracle Cloud Always Free, Hetzner, DigitalOcean).
- **Docker** and **Docker Compose v2** (`docker compose version`).
- **Tailscale** installed on the VPS with **Funnel** enabled on your tailnet.
- **Telegram Bot Token** from [@BotFather](https://t.me/BotFather) and your numeric Telegram ID from [@userinfobot](https://t.me/userinfobot).
- **Google Cloud Project** with **Google Health API v4** enabled.

> **Zero Public Firewall Ports:** Telegram uses outbound long polling, and Docker binds FastAPI strictly to `127.0.0.1:8080` on the host. Tailscale Funnel proxies HTTPS traffic **only** to `/oauth/callback`. You do not need to open ports `80`, `443`, or `8080` in your VPS firewall.

---

## 2. Prepare the VPS & Docker

On a fresh Ubuntu/Debian VPS:

```bash
sudo apt-get update && sudo apt-get install -y ca-certificates curl git python3
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker "$USER"
# Log out and back in (or run `newgrp docker`) so group membership takes effect
docker compose version
```

Clone the repository:

```bash
git clone https://github.com/frbelotto/health-coach-bot.git
cd health-coach-bot
```

---

## 3. Configure Tailscale Funnel (`/oauth/callback` Only)

1. Install and authenticate Tailscale on the VPS:
   ```bash
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up
   ```
2. In the [Tailscale Admin Console](https://login.tailscale.com/admin/dns):
   - Enable **MagicDNS**.
   - Enable **HTTPS Certificates**.
   - Ensure your ACL policy allows **Funnel** for this node (if not yet enabled, `tailscale funnel` will print a direct one-click URL to enable it).
3. Clear any legacy Serve/Funnel rules and expose **only** `/oauth/callback`:
   ```bash
   tailscale serve reset
   tailscale funnel reset
   tailscale funnel --bg --set-path /oauth/callback http://127.0.0.1:8080/oauth/callback
   tailscale funnel status
   ```
4. Note your public HTTPS callback URL:
   ```text
   https://<your-machine>.<your-tailnet>.ts.net/oauth/callback
   ```

> **Security check:** `/healthz` and `/oauth/start` (removed) are **not** reachable via Funnel. Only `/oauth/callback` is exposed externally.

---

## 4. Google Cloud OAuth 2.0 & Google Health API v4

Official references:
- Google Health API Setup: https://developers.google.com/health/setup
- Google Health API Scopes: https://developers.google.com/health/scopes
- `users.getIdentity` Reference: https://developers.google.com/health/reference/rest/v4/users/getIdentity
- Troubleshooting `ACCOUNT_NOT_LINKED`: https://developers.google.com/health/troubleshooting#412-precondition-failed

### 4.1 Enable the API & Create Credentials
1. Open https://console.developers.google.com/apis/library/health.googleapis.com and click **Enable**.
2. Open https://console.developers.google.com/apis/credentials → **+ Create Credentials → OAuth client ID**.
3. Select **Web application**, name it (e.g., `Mini Health Coach`), and add your Funnel URL under **Authorized redirect URIs**:
   ```text
   https://<your-machine>.<your-tailnet>.ts.net/oauth/callback
   ```
4. Save the **Client ID** and **Client Secret**.

### 4.2 Consent Screen (`In Production` vs `Testing`)
- **Recommended (`In Production` — External, up to 100 unverified users):**
  - Under **Google Auth Platform → Audience**, click **Publish App**.
  - Unverified external apps support up to **100 users** without 7-day refresh token expiration. Users will see Google's *"Google hasn't verified this app"* screen and click **Advanced → Continue**.
  - Keep `OAUTH_TESTING_EXPIRY_ALERT=false` in `.env`.
- **Alternative (`Testing` mode):**
  - Keep the app in **Testing**, manually add each friend's Google email under **Test users**, and set `OAUTH_TESTING_EXPIRY_ALERT=true` in `.env` so users receive 6th-day renewal reminders before their 7-day token expires.

### 4.3 Requested Scopes & Account Linking
The bot requests these 5 Google Health scopes:
- `https://www.googleapis.com/auth/googlehealth.nutrition.writeonly`
- `https://www.googleapis.com/auth/googlehealth.nutrition.readonly`
- `https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly`
- `https://www.googleapis.com/auth/googlehealth.sleep.readonly`
- `https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly`

During `/oauth/callback`, the bot calls [`users.getIdentity`](https://developers.google.com/health/reference/rest/v4/users/getIdentity). If a user's Google account has not completed Google Health onboarding (`400 ACCOUNT_NOT_LINKED`), the bot revokes the token immediately, persists nothing, and instructs the user to finish linking first.

---

## 5. Configure `.env`

Copy `.env.example` and lock down permissions:

```bash
cp .env.example .env
chmod 600 .env
```

Generate the **mandatory** Fernet encryption key (works on any host with Python 3 stdlib, without needing `cryptography` installed locally):

```bash
python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
# Or, if cryptography is already installed locally:
# python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### Environment Variable Reference

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | **Yes** | — | Bot token from `@BotFather`. |
| `ADMIN_TELEGRAM_USER_ID` | **Yes** | — | Numeric Telegram ID of the administrator (`@userinfobot`). |
| `TOKEN_ENCRYPTION_KEY` | **Yes** | — | Fernet key encrypting all non-key personal, health, Coach style/tip, conversation, announcement, identity, OAuth token, and BYOK key columns in SQLite. Startup aborts if missing/invalid. |
| `GOOGLE_CLIENT_ID` | **Yes** | — | Google Cloud OAuth 2.0 Web Client ID. |
| `GOOGLE_CLIENT_SECRET` | **Yes** | — | Google Cloud OAuth 2.0 Web Client Secret. |
| `GOOGLE_REDIRECT_URI` | **Yes** | `http://127.0.0.1:8080/oauth/callback` | Set to `https://<your-machine>.<your-tailnet>.ts.net/oauth/callback`. |
| `DATABASE_PATH` | No | `data/health_coach.db` | SQLite database path (set to `/app/data/health_coach.db` automatically in `docker-compose.yml`). |
| `I18N_LOCALES_DIR` | No | `locales` | Ephemeral lazy locale cache path (set to `/app/locales` automatically in `docker-compose.yml`). |
| `OAUTH_HOST` | No | `127.0.0.1` | Set to `0.0.0.0` automatically inside `docker-compose.yml` (host port still binds `127.0.0.1:8080:8080`). |
| `OAUTH_PORT` | No | `8080` | Local FastAPI port. |
| `MAX_USERS` | No | `100` | Hard cap on registered users (`1..100`). |
| `INVITE_TTL_DAYS` | No | `7` | Expiration window in days for `/invite` links (`1..30`). |
| `OAUTH_TESTING_EXPIRY_ALERT` | No | `false` | Enable 6-day OAuth renewal alerts (only needed in Google Cloud *Testing* mode). |
| `DRAFT_TTL_MINUTES` | No | `1440` | Expiration window in minutes for unconfirmed meal drafts (`5..10080`, 24h default, up to 7 days). |
| `DRAFT_AUTO_REFINE_MINUTES` | No | `30` | Window in minutes during which free-form text/voice messages auto-refine the latest active draft (`1..180`). Replying directly to any open preview message still refines it anytime within `DRAFT_TTL_MINUTES`. |
| `UNDO_RETENTION_DAYS` | No | `7` | Retention window in days for post-save Undo entries (`1..90`). |
| `COACH_HISTORY_LIMIT` | No | `14` | Per-user Coach short-term memory message limit (`2..40`). |
| `OPENFOODFACTS_USER_AGENT` | No | `MiniHealthCoach/<version> (...)` | Descriptive `User-Agent` sent to Open Food Facts API v2 (uses `app.__version__`). |
| `TELEMETRY_RETENTION_DAYS` | No | `90` | Retention window in days for metadata-only `telemetry_events` rows (`7..365`). |
| `ADMIN_ALERTS_ENABLED` | No | `true` | Enable proactive Telegram alerts to admin on startup/restart and critical unhandled errors. |
| `ADMIN_ALERT_COOLDOWN_SECONDS` | No | `300` | Per-signature cooldown window in seconds for critical admin alerts (`30..3600`). |
| `FEEDBACK_COOLDOWN_SECONDS` | No | `300` | Per-user cooldown in seconds between confirmed `/feedback` reports (`0..3600`). |
| `LOGFIRE_TOKEN` | No | — | Optional Pydantic Logfire token; leaves external tracing 100% inert when unset. Exports metadata/traces only (`include_content=False`, `include_binary_content=False`, OAuth `code`/`state` scrubbed, `/healthz` excluded). |

> **No `.env` LLM or Weekly Schedule Variables:** LLM keys are configured per user via `/llm` (BYOK), and weekly summaries are opt-in per user via `/profile`.

---

## 6. Start, Verify & Update with Docker Compose

Build and start the container:

```bash
docker compose up -d --build
docker compose logs -f
```

Verify network isolation and health:

```bash
# Local healthcheck on VPS (expected: {"status":"ok"})
curl http://127.0.0.1:8080/healthz
```

From an external device (e.g., phone on cellular with Tailscale OFF):
- `https://<your-machine>.<your-tailnet>.ts.net/healthz` → **404**
- `https://<your-machine>.<your-tailnet>.ts.net/oauth/callback` → **400** (*"Missing OAuth parameters"*)

### Container Security Hardening
The image and Compose stack enforce:
- Unprivileged runtime user `appuser` (`10001:10001`)
- `cap_drop: [ALL]` and `no-new-privileges:true`
- Persistent named volume `health-coach-data` mounted at `/app/data` (`health_coach.db` and WAL/SHM files)
- Ephemeral `/app/locales` inside the container (regenerated lazily on demand per language)
- Bounded container log rotation (`json-file`, `max-size: 10m`, `max-file: 3`, capped at 30 MB) to prevent disk exhaustion on error loops

### Updating to a New Version

> **Note:** On startup, `Database.init()` calls `init_schema_and_verify_key()` (`app/db/schema.py`), which initializes missing tables in WAL mode and verifies `TOKEN_ENCRYPTION_KEY` against existing encrypted rows. **Back up `health-coach-data` first** and keep your existing `TOKEN_ENCRYPTION_KEY` unchanged in `.env`.

```bash
git pull
docker compose up -d --build
```

---

## 7. Admin Operations

1. **Complete your own 3-step onboarding** in Telegram (`/start` → `/llm` → language/timezone → `/auth`).
2. **Invite users:**
   - `/invite [--lang <locale>] [--no-guide] [label]` — creates a single-use invite link (`https://t.me/<bot>?start=inv_<token>`, enforcing `MAX_USERS`) followed by a ready-to-forward localized onboarding guide message (defaulting to your Telegram UI language, translated lazily on first use in one LLM call and cached by template hash in `/app/locales/<lang>/invite_guide.json`; `--no-guide` sends only the admin summary).
   - The forwardable guide message contains zero admin metadata (`X/100` capacity, user limit, or internal label).
   - If lazy translation fails (missing `/llm` config, temporary AI provider outage, or validation failure after a 1-shot `DEFAULT` repair retry), Message 2 is still delivered cleanly in English (without caching the fallback) followed by a separate admin-only `⚠️ Admin notice (do not forward)` explaining the classified reason.
   - You receive a Telegram notification whenever an invite is redeemed, showing the user's identity and updated capacity (`X/100`).
3. **List users:**
   - `/users` — shows all registered users, roles, languages/timezones, and pending invite count.
4. **Revoke a member:**
   - `/revoke <telegram_user_id>` — revokes their Google OAuth token, cancels pending retries, clears `BotCommandScopeChat`, and cascade-deletes all SQLite rows. (Admin self-revocation is blocked.)
5. **Broadcast operational notices (`/announce`):**
   - `/announce [text]` (or send `/announce` alone and reply with the message; `/cancel` aborts) creates an ephemeral 30-minute confirmation preview with **0 LLM calls**, showing recipient counts (`Send now (09:00–18:00 local)`, `Queue for 09:00 local time`, `Skipped (24h anti-spam cooldown)`) and target locales.
   - On **Confirm**, the bot translates once per eligible recipient locale via your BYOK `FAST` model (falling back cleanly to the original text per locale if `/llm` is unconfigured or translation fails), sends immediately to users in `09:00–18:00` local time (`Semaphore(3)`, `0.05s` throttle, `RetryAfter` backoff), and stores off-hours messages Fernet-encrypted in `pending_announcements` to be dispatched every 15 minutes once each recipient's `09:00` local window opens.
   - Safeguards: excludes the admin from recipients, enforces a persistent 24-hour anti-spam cooldown per user (including already-queued users), and never logs announcement message text or recipient PII.
   - `/announce status` reports onboarded recipient counts, business-hours eligibility, off-hours eligibility, pending queue count, and cooldown count without sending anything.
6. **Inspect telemetry, alerts & optional Logfire (`/stats`):**
   - `/stats` (defaults to `7d`; also accepts `/stats 7d`, `/stats 30d`, and inline `[7d]` / `[30d]` / `[🔄 Refresh]` buttons) shows onboarding funnel, 24h/7d/30d active users, feature usage (including `feedback_sent`), p50/p95 latencies, retry/fallback counts, average AI token usage, and runtime health (uptime, SQLite `db+wal+shm`, `locales/` cache size, retry queue depth, and Logfire status).
   - Proactive Telegram alerts notify `ADMIN_TELEGRAM_USER_ID` on startup/restart and unhandled critical errors when `ADMIN_ALERTS_ENABLED=true` (rate-limited by `ADMIN_ALERT_COOLDOWN_SECONDS`).
   - To enable optional external tracing in Pydantic Logfire, create a write token in Logfire (**Settings → Write Tokens → Create write token**), set `LOGFIRE_TOKEN=pylf_v1_...` in `.env` (or `.env.staging`), and recreate the container. Leave it unset to keep Logfire 100% inert.

---

## 8. Backup & Restore

> **Critical:** Encrypted user profiles, identity fields, conversation history, drafts, OAuth tokens, and BYOK keys in SQLite **cannot** be decrypted without the exact `TOKEN_ENCRYPTION_KEY` used to write them. Always back up `.env` (or `TOKEN_ENCRYPTION_KEY`) and the `health-coach-data` volume together.

**Create a backup:**

```bash
docker compose stop
docker run --rm -v health-coach-data:/data -v "$(pwd)":/backup alpine \
  tar czf /backup/health-coach-data-$(date +%F).tar.gz -C /data .
docker compose start
```

**Restore a backup onto a new host:**

```bash
docker volume create health-coach-data
docker run --rm -v health-coach-data:/data -v "$(pwd)":/backup alpine \
  tar xzf /backup/health-coach-data-YYYY-MM-DD.tar.gz -C /data
# Ensure .env contains the matching TOKEN_ENCRYPTION_KEY, then:
docker compose up -d --build
```

> **Parallel Staging & Auto-Deploy:** To run an isolated staging container (`health-coach-bot-staging` on `127.0.0.1:8081`) alongside production — including sanitized DB snapshots (`scripts/sync_staging_db.sh`) and optional `systemd` timer auto-deploy — see the **[Staging & Auto-Deploy Guide](STAGING_GUIDE.md)**.

---

## 9. Operational Troubleshooting

| Symptom | Cause | Resolution |
| --- | --- | --- |
| Startup fails: `TOKEN_ENCRYPTION_KEY is required` | Missing or invalid Fernet key in `.env` | Generate a key with `Fernet.generate_key()` and set `TOKEN_ENCRYPTION_KEY` in `.env`. |
| `InvalidToken` / decryption error on startup or read | `TOKEN_ENCRYPTION_KEY` changed after DB creation | Restore the original `TOKEN_ENCRYPTION_KEY` or reset with `docker compose down -v` (fresh DB). |
| `/oauth/callback` unreachable from phone | Tailscale Funnel not running or wrong path | Run `tailscale funnel status` and ensure `--set-path /oauth/callback http://127.0.0.1:8080/oauth/callback` is active. |
| Production `/oauth/callback` stopped working after staging setup | `tailscale serve` was run on port `443`, disabling Funnel | Reset and re-register both routes with `tailscale funnel --bg --set-path /oauth/callback http://127.0.0.1:8080/oauth/callback` and `tailscale funnel --bg --set-path /staging/oauth/callback http://127.0.0.1:8081/oauth/callback`. |
| Google `redirect_uri_mismatch` | `GOOGLE_REDIRECT_URI` differs from Google Cloud Console | Match `https://<node>.ts.net/oauth/callback` (production) or `/staging/oauth/callback` (staging) identically in the corresponding `.env*` file and Google Cloud Credentials. |
| Users hit 7-day OAuth expiry | Google Cloud app is still in *Testing* mode | Publish app to **In Production** (<=100 users) or set `OAUTH_TESTING_EXPIRY_ALERT=true`. |
