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
| `MEDIA_CACHE_DIR` | No | `data/media_cache` | Legacy media cleanup directory (set to `/app/data/media_cache` in `docker-compose.yml`; new meal photos stay in memory). |
| `I18N_LOCALES_DIR` | No | `locales` | Ephemeral lazy locale cache path (set to `/app/locales` automatically in `docker-compose.yml`). |
| `OAUTH_HOST` | No | `127.0.0.1` | Set to `0.0.0.0` automatically inside `docker-compose.yml` (host port still binds `127.0.0.1:8080:8080`). |
| `OAUTH_PORT` | No | `8080` | Local FastAPI port. |
| `MAX_USERS` | No | `100` | Hard cap on registered users (`1..100`). |
| `INVITE_TTL_DAYS` | No | `7` | Expiration window in days for `/invite` links (`1..30`). |
| `OAUTH_TESTING_EXPIRY_ALERT` | No | `false` | Enable 6-day OAuth renewal alerts (only needed in Google Cloud *Testing* mode). |
| `DRAFT_TTL_MINUTES` | No | `30` | Expiration window for unconfirmed meal drafts (`5..180`). |
| `UNDO_RETENTION_DAYS` | No | `7` | Retention window in days for post-save Undo entries (`1..90`). |
| `COACH_HISTORY_LIMIT` | No | `14` | Per-user Coach short-term memory message limit (`2..40`). |
| `OPENFOODFACTS_USER_AGENT` | No | `MiniHealthCoach/0.1 (...)` | Descriptive `User-Agent` sent to Open Food Facts API v2. |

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
- Persistent named volume `health-coach-data` mounted at `/app/data` (`health_coach.db`, plus legacy `media_cache/` cleanup on upgraded volumes)
- Ephemeral `/app/locales` inside the container (regenerated lazily on demand per language)
- Bounded container log rotation (`json-file`, `max-size: 10m`, `max-file: 3`, capped at 30 MB) to prevent disk exhaustion on error loops

### Updating to a New Version

> **Note:** Upgrading from a pre-encryption database runs an automatic, **one-way** startup migration (`Database.init()`) that encrypts legacy personal, health, conversation, and identity columns in place and runs `VACUUM`. Startup `Database.init()` also applies idempotent schema migrations automatically (such as adding v0.3.0 Coach Style, extended profile, and announcement columns/tables) without manual SQL steps. **Back up `health-coach-data` first** and keep your existing `TOKEN_ENCRYPTION_KEY` unchanged in `.env` — downgrading back to an older commit after migration is not supported without restoring the pre-upgrade backup.

```bash
git pull
docker compose up -d --build
```

### Upgrading from Single-User (`main`) to Multi-User BYOK

If you are upgrading an existing single-user deployment from `main`:

1. **Back up the existing `health-coach-data` volume first** (see [Backup & Restore](#8-backup--restore) below).
2. **Update `.env`:**
   - Rename `ALLOWED_TELEGRAM_USER_ID` → `ADMIN_TELEGRAM_USER_ID`.
   - Ensure `TOKEN_ENCRYPTION_KEY` is set to a valid Fernet key (now mandatory at startup).
   - Update `GOOGLE_REDIRECT_URI` to your Tailscale Funnel callback URL (`https://<your-machine>.<your-tailnet>.ts.net/oauth/callback`) and ensure the same URI is authorized in Google Cloud Console.
   - Remove deprecated single-user variables (`PUBLIC_BASE_URL`, `I18N_CONFIG_DIR`, `LLM_*`, central provider API key/base-URL variables, and `WEEKLY_SUMMARY_*`).
3. **Switch Tailscale from Serve to Funnel (`/oauth/callback` only):**
   ```bash
   tailscale serve reset
   tailscale funnel reset
   tailscale funnel --bg --set-path /oauth/callback http://127.0.0.1:8080/oauth/callback
   ```
4. **Reset the single-user SQLite volume and redeploy** (because the SQLite schema transitioned from single-user `id=1` tables to multi-tenant `users` foreign keys):
   ```bash
   git pull
   docker compose down -v
   docker compose up -d --build
   ```
5. **Complete the 3-step admin onboarding in Telegram** (`/start` → `/llm` → language/timezone → `/auth`).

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
   - `/revoke <telegram_user_id>` — revokes their Google OAuth token, cancels pending retries, wipes `media_cache/<user_id>/`, clears `BotCommandScopeChat`, and cascade-deletes all SQLite rows. (Admin self-revocation is blocked.)
5. **Broadcast operational notices (`/announce`):**
   - `/announce [text]` (or send `/announce` alone and reply with the message; `/cancel` aborts) creates an ephemeral 30-minute confirmation preview with **0 LLM calls**, showing recipient counts (`Send now (09:00–18:00 local)`, `Queue for 09:00 local time`, `Skipped (24h anti-spam cooldown)`) and target locales.
   - On **Confirm**, the bot translates once per eligible recipient locale via your BYOK `FAST` model (falling back cleanly to the original text per locale if `/llm` is unconfigured or translation fails), sends immediately to users in `09:00–18:00` local time (`Semaphore(3)`, `0.05s` throttle, `RetryAfter` backoff), and stores off-hours messages Fernet-encrypted in `pending_announcements` to be dispatched every 15 minutes once each recipient's `09:00` local window opens.
   - Safeguards: excludes the admin from recipients, enforces a persistent 24-hour anti-spam cooldown per user (including already-queued users), and never logs announcement message text or recipient PII.
   - `/announce status` reports onboarded recipient counts, business-hours eligibility, off-hours eligibility, pending queue count, and cooldown count without sending anything.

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

---

## 9. Parallel Staging / Testing Environment (Same VPS)

You can run an isolated **staging container** (`health-coach-bot-staging` on `127.0.0.1:8081`) alongside production (`health-coach-bot` on `127.0.0.1:8080`) on the same VPS with **zero changes to `app/` or `docker-compose.yml`**.

### 9.1 Overview & Prerequisites

- **Strict isolation:** Staging runs under Compose project `health-coach-staging`, uses its own named volume (`health-coach-staging_health-coach-data`), binds host loopback `127.0.0.1:8081`, and loads `.env.staging`.
- **Docker Compose requirement:** `docker-compose.staging.yml` uses `!override` tags to replace `env_file` and `ports` without editing `docker-compose.yml`, which requires **Docker Compose v2.24+** (`docker compose version`).
- **No shared live SQLite volume:** Staging is populated on demand via an online, sanitized SQLite snapshot (`scripts/sync_staging_db.sh`) or wiped cleanly with `--reset`.

### 9.2 Set Up a Separate Checkout with `git worktree`

Keep your production checkout (e.g., `~/health-coach-bot`) pinned to `main`, and test feature branches in a sibling worktree:

```bash
cd ~/health-coach-bot
git worktree add ../health-coach-bot-staging <branch-name>
```

> **Note on older branches:** If you check out a branch created before `docker-compose.staging.yml` existed, copy or reference `docker-compose.staging.yml` and `scripts/` from `main` (or rebase the branch onto `main`).

### 9.3 Create a Staging Bot (`@BotFather`) & Configure `.env.staging`

1. Open [@BotFather](https://t.me/BotFather) on Telegram and create a second bot (e.g., `@MiniHealthCoachStagingBot`). Never reuse your production `TELEGRAM_BOT_TOKEN` (Telegram long polling fails with `409 Conflict`).
2. Inside the **staging worktree** (avoid keeping a duplicate copy of secrets in the production checkout), copy the staging env template and restrict permissions:
   ```bash
   cd ../health-coach-bot-staging
   cp .env.staging.example .env.staging
   chmod 600 .env.staging
   ```
3. Fill in `.env.staging`:
   - `TELEGRAM_BOT_TOKEN` — token from your new staging bot.
   - `ADMIN_TELEGRAM_USER_ID` — same numeric Telegram ID as production.
   - `GOOGLE_CLIENT_ID` & `GOOGLE_CLIENT_SECRET` — same OAuth 2.0 Web Client credentials as production (required so your snapshotted `refresh_token` works immediately).
   - `GOOGLE_REDIRECT_URI` — `https://<your-machine>.<your-tailnet>.ts.net/staging/oauth/callback`.
   - `TOKEN_ENCRYPTION_KEY` — same Fernet key as production when loading snapshots via `scripts/sync_staging_db.sh`. *(If you plan to run staging permanently clean via `--reset`, you may generate a separate Fernet key instead.)*
   - `MAX_USERS=5` and `OAUTH_TESTING_EXPIRY_ALERT=false` (recommended defaults).

> **WARNING — Shared `GOOGLE_CLIENT_ID` revocation risk:** Because staging reuses production's `GOOGLE_CLIENT_ID`, running `/disconnect` or `/delete_data` on the staging bot with your connected admin Google account calls Google's revocation endpoint (RFC 7009) and invalidates the **entire grant** for that `client_id` — immediately disconnecting your live production bot too. Only test revocation flows with a separate throwaway Google account or a dedicated OAuth client.

### 9.4 Expose `/staging/oauth/callback` via Tailscale Funnel & Google Cloud Console

Leave production's Funnel mount untouched and add a second path mount pointing to the staging loopback port:

```bash
# Production (leave untouched):
# tailscale funnel --bg --set-path /oauth/callback http://127.0.0.1:8080/oauth/callback

# Staging:
tailscale funnel --bg --set-path /staging/oauth/callback http://127.0.0.1:8081/oauth/callback
tailscale funnel status
```

> **WARNING — Do not run `tailscale serve` on port `443`:** Running `tailscale serve` on port `443` while Funnel is active disables Funnel on that port and breaks production's `/oauth/callback`. Always use `tailscale funnel --bg --set-path ...`.

In **Google Cloud Console** (https://console.developers.google.com/apis/credentials), open your existing **OAuth 2.0 Web Client** and add the staging callback as an additional **Authorized redirect URI**:

```text
https://<your-machine>.<your-tailnet>.ts.net/staging/oauth/callback
```

No new GCP project or OAuth consent screen is required.

### 9.5 Populate or Reset the Staging Database (`scripts/sync_staging_db.sh`)

`scripts/sync_staging_db.sh` uses Python's stdlib `sqlite3.Connection.backup()` inside Docker containers (zero extra host dependencies beyond Docker).

**Default mode — sanitized online snapshot (zero production downtime):**

```bash
./scripts/sync_staging_db.sh
```

If `health-coach-bot-staging` is currently running, the script **refuses by default** to protect SQLite WAL files. Pass `--restart` (stop → swap → start) or `--stop` (stop → swap → leave stopped) to manage it in one command:

```bash
./scripts/sync_staging_db.sh --restart
```

| Category | Tables | Action |
| --- | --- | --- |
| **Kept (admin only)** | `users` (admin row only), `user_llm_config`, `oauth_tokens`, `user_profile` | Retained as-is except `weekly_summary_enabled = 0` (re-enable manually via `/profile` when testing weekly summaries). |
| **Deleted via cascade** | All non-admin rows in `users` and dependent tables | Removed via `ON DELETE CASCADE` so third-party PII, keys, and tokens never enter staging. |
| **Purged completely** | `pending_announcements`, `invite_tokens`, `oauth_states`, `meal_drafts`, `logged_entries`, `coach_messages` | Cleared unconditionally (avoids stale draft `preview_message_id` collisions and duplicate queues). |
| **Page scrubbing** | SQLite file (`health_coach.db`) | `PRAGMA secure_delete = ON`, `VACUUM`, and `PRAGMA wal_checkpoint(TRUNCATE)` scrub deleted ciphertexts from free pages; volume permissions are enforced at `10001:10001`, dir `0700`, db `0600`. |

**Clean-slate reset mode (for fresh onboarding, `/invite`, and lazy i18n tests):**

```bash
./scripts/sync_staging_db.sh --reset
# Or, if staging is running:
./scripts/sync_staging_db.sh --reset --stop
```

**Environment overrides:**

| Variable | Default | Purpose |
| --- | --- | --- |
| `PROD_CONTAINER` | `health-coach-bot` | Running production container used for online WAL backup. |
| `STAGING_CONTAINER` | `health-coach-bot-staging` | Staging container checked/stopped/restarted during swap or reset. |
| `PROD_VOLUME` | Auto-detected from `PROD_CONTAINER` | Fallback production volume for read-only backup when production is stopped. |
| `STAGING_VOLUME` | Auto-detected or `health-coach-staging_health-coach-data` | Target staging volume (script aborts if equal to `PROD_VOLUME`). |
| `STAGING_ENV_FILE` | `.env.staging` | File read safely (line-by-line, never sourced) for `ADMIN_TELEGRAM_USER_ID`. |
| `ADMIN_TELEGRAM_USER_ID` | From `STAGING_ENV_FILE` | Numeric Telegram ID preserved in the sanitized snapshot. |
| `HELPER_IMAGE` | `PROD`/`STAGING` image or `python:3.15-slim` | Image used for temporary sanitize/swap/reset containers. |

### 9.6 Start, Verify & Day-to-Day Branch Testing

Run staging commands from the staging worktree (note `-p health-coach-staging` and both `-f` files):

```bash
cd ../health-coach-bot-staging

# Build and start staging
docker compose -p health-coach-staging -f docker-compose.yml -f docker-compose.staging.yml up -d --build

# Follow logs
docker compose -p health-coach-staging -f docker-compose.yml -f docker-compose.staging.yml logs -f

# Stop staging when idle
docker compose -p health-coach-staging -f docker-compose.yml -f docker-compose.staging.yml stop
```

**Verify isolation and routing:**

```bash
# Local staging healthcheck on VPS (expected: {"status":"ok"})
curl http://127.0.0.1:8081/healthz

# Confirm production is still healthy and untouched
curl http://127.0.0.1:8080/healthz
```

From an external device (phone on cellular with Tailscale OFF):
- `https://<your-machine>.<your-tailnet>.ts.net/staging/healthz` → **404**
- `https://<your-machine>.<your-tailnet>.ts.net/staging/oauth/callback` → **400** (*"Missing OAuth parameters"*)
- `https://<your-machine>.<your-tailnet>.ts.net/oauth/callback` → **400** (*"Missing OAuth parameters"*, production still working)

**Switch branches in the staging worktree:**

```bash
cd ../health-coach-bot-staging
git fetch origin
git checkout <another-branch>
docker compose -p health-coach-staging -f docker-compose.yml -f docker-compose.staging.yml up -d --build
```

**Full teardown (leaves production untouched):**

```bash
cd ../health-coach-bot-staging
docker compose -p health-coach-staging -f docker-compose.yml -f docker-compose.staging.yml down -v
tailscale funnel --https=443 --set-path /staging/oauth/callback off
cd ~/health-coach-bot
git worktree remove ../health-coach-bot-staging
```

### 9.7 Branch Lifecycle & Worktree Maintenance

- **No permanent `staging` branch:** Keep the **worktree directory** (`../health-coach-bot-staging`) long-lived, not a dedicated `staging` Git branch. Once the staging setup is merged into `main`, every future branch created from `main` automatically inherits `docker-compose.staging.yml`, `scripts/sync_staging_db.sh`, and this guide—temporary feature/setup branches can be deleted normally after merging.
- **What persists across `git checkout`:** Switching branches inside `../health-coach-bot-staging` never removes or overwrites your staging configuration or infrastructure:
  - `.env.staging` (ignored by Git via `.env.*`)
  - The `health-coach-staging_health-coach-data` Docker volume
  - The Tailscale Funnel `/staging/oauth/callback` route
  - The Google Cloud OAuth **Authorized redirect URI**
- **Git worktree constraint (`main` in one place only):** Git does not allow checking out the same branch (`main`) in two worktrees simultaneously. Keep `~/health-coach-bot` on `main` and check out feature branches (`feat/...`, `fix/...`) in `../health-coach-bot-staging`. To run `main` itself in staging, use detached `HEAD`:
  ```bash
  cd ../health-coach-bot-staging
  git fetch origin
  git checkout --detach origin/main
  ```
- **Post-merge routine & cleanup:** After merging a tested branch into `main`:
  ```bash
  # 1. Update production
  cd ~/health-coach-bot
  git pull
  docker compose up -d --build

  # 2. Park staging, prune deleted remote refs, and clean up the merged local branch
  cd ../health-coach-bot-staging
  docker compose -p health-coach-staging -f docker-compose.yml -f docker-compose.staging.yml stop
  git fetch origin --prune
  git checkout --detach origin/main   # or switch straight to the next feature branch
  git branch -d <merged-branch>
  ```

### 9.8 Operational Notes

- **Real Google Health API v4 writes:** Staging connects to the real Google Health API (there is no dry-run mock layer). After saving test meals in staging, tap the post-save **Undo** button to remove them from your Google Health account.
- **Do not run `/disconnect` or `/delete_data` on your admin account in staging:** Because staging shares production's `GOOGLE_CLIENT_ID`, revoking the admin token in staging invalidates your live production Google OAuth grant as well (RFC 7009). Use a separate Google account or OAuth client to test revocation flows.
- **Save RAM on small VPS instances:** Keep the staging container stopped (`docker compose ... stop`) whenever you are not actively testing a branch.

---

## 10. Operational Troubleshooting

| Symptom | Cause | Resolution |
| --- | --- | --- |
| Startup fails: `TOKEN_ENCRYPTION_KEY is required` | Missing or invalid Fernet key in `.env` | Generate a key with `Fernet.generate_key()` and set `TOKEN_ENCRYPTION_KEY` in `.env`. |
| `InvalidToken` / decryption error on startup or read | `TOKEN_ENCRYPTION_KEY` changed after DB creation | Restore the original `TOKEN_ENCRYPTION_KEY` or reset with `docker compose down -v` (fresh DB). |
| `/oauth/callback` unreachable from phone | Tailscale Funnel not running or wrong path | Run `tailscale funnel status` and ensure `--set-path /oauth/callback http://127.0.0.1:8080/oauth/callback` is active. |
| Production `/oauth/callback` stopped working after staging setup | `tailscale serve` was run on port `443`, disabling Funnel | Reset and re-register both routes with `tailscale funnel --bg --set-path /oauth/callback http://127.0.0.1:8080/oauth/callback` and `tailscale funnel --bg --set-path /staging/oauth/callback http://127.0.0.1:8081/oauth/callback`. |
| Google `redirect_uri_mismatch` | `GOOGLE_REDIRECT_URI` differs from Google Cloud Console | Match `https://<node>.ts.net/oauth/callback` (production) or `/staging/oauth/callback` (staging) identically in the corresponding `.env*` file and Google Cloud Credentials. |
| Users hit 7-day OAuth expiry | Google Cloud app is still in *Testing* mode | Publish app to **In Production** (<=100 users) or set `OAUTH_TESTING_EXPIRY_ALERT=true`. |
