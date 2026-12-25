# Staging & Auto-Deploy Guide — Mini Health Coach

Run an isolated **staging container** (`health-coach-bot-staging` on `127.0.0.1:8081`) alongside production (`health-coach-bot` on `127.0.0.1:8080`) on the same Linux VPS with **zero changes to `app/` or `docker-compose.yml`**.

> For production VPS provisioning, Docker installation, Google Cloud OAuth setup, backups, and admin commands, see the **[Setup & Deployment Guide](SETUP_GUIDE.md)**.

---

## 1. Overview & Prerequisites

- **Strict isolation:** Staging runs under Compose project `health-coach-staging`, uses its own named volume (`health-coach-staging_health-coach-data`), binds host loopback `127.0.0.1:8081`, and loads `.env.staging`.
- **Docker Compose requirement:** `docker-compose.staging.yml` uses `!override` tags to replace `env_file` and `ports` without editing `docker-compose.yml`, which requires **Docker Compose v2.24+** (`docker compose version`).
- **No shared live SQLite volume:** Staging is populated on demand via an online, sanitized SQLite snapshot (`scripts/sync_staging_db.sh`) or wiped cleanly with `--reset`.

---

## 2. Set Up a Separate Checkout with `git worktree`

Keep your production checkout (e.g., `~/health-coach-bot`) pinned to `main` (stable production), and track the dedicated `staging` branch (`origin/staging`) in a sibling worktree:

```bash
cd ~/health-coach-bot
git fetch origin
git worktree add -B staging ../health-coach-bot-staging origin/staging
```

> **First-time setup:** If `origin/staging` does not exist on GitHub yet, create it from `main` (or push a working branch via `git push origin HEAD:staging`) before running `git worktree add`.
>
> **Note on older branches:** If you deploy a branch created before `docker-compose.staging.yml` existed, copy or reference `docker-compose.staging.yml` and `scripts/` from `main` (or rebase the branch onto `main`).

---

## 3. Create a Staging Bot (`@BotFather`) & Configure `.env.staging`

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

---

## 4. Expose `/staging/oauth/callback` via Tailscale Funnel & Google Cloud Console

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

---

## 5. Populate or Reset the Staging Database (`scripts/sync_staging_db.sh`)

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
| **Schema fail-closed check** | `KNOWN_TABLES` allowlist | `sanitize_staging_db.py` inspects `sqlite_master` and aborts immediately (`RuntimeError`) if any unexpected table exists outside `KNOWN_TABLES`, preventing silent PII leaks across schema additions. |
| **Kept (admin only)** | `users` (admin row only), `RETAIN_ADMIN_TABLES` (`user_llm_config`, `oauth_tokens`, `user_profile`) | Retained for `ADMIN_TELEGRAM_USER_ID` (with `weekly_summary_enabled = 0`); non-admin rows in `RETAIN_ADMIN_TABLES` are also explicitly deleted (`DELETE FROM <table> WHERE telegram_user_id != ?`) and post-verified rather than relying solely on `ON DELETE CASCADE`. |
| **Deleted via cascade** | All non-admin rows in `users` | Removed via `DELETE FROM users WHERE telegram_user_id != ?` with `PRAGMA foreign_keys = ON` so third-party PII, keys, and tokens never enter staging. |
| **Purged completely** | `pending_announcements`, `invite_tokens`, `oauth_states`, `meal_drafts`, `logged_entries`, `coach_messages` | Cleared unconditionally (avoids stale draft `preview_message_id` collisions and duplicate queues). |
| **Page scrubbing** | SQLite file (`${DB_FILENAME}`) | `PRAGMA secure_delete = ON`, `VACUUM`, and `PRAGMA wal_checkpoint(TRUNCATE)` scrub deleted ciphertexts from free pages; volume permissions are enforced at `10001:10001`, dir `0700`, db `0600`. |

**Clean-slate reset mode (for fresh onboarding, `/invite`, and lazy i18n tests):**

```bash
./scripts/sync_staging_db.sh --reset
# Or, if staging is running:
./scripts/sync_staging_db.sh --reset --stop
```

(`--reset` removes `${DB_FILENAME}*` and any leftover legacy cache directory, leaving `/data` owned by `10001:10001` with mode `0700`.)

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
| `DB_FILENAME` | `health_coach.db` | SQLite database filename inside `/app/data` (and `/data` in volume helpers). |

---

## 6. Start, Verify & Day-to-Day Branch Testing

Run staging commands from the staging worktree (`docker-compose.staging.yml` sets `name: health-coach-staging` automatically, so `-p health-coach-staging` is not needed):

```bash
cd ../health-coach-bot-staging

# Build and start staging
docker compose -f docker-compose.yml -f docker-compose.staging.yml up -d --build

# Follow logs
docker compose -f docker-compose.yml -f docker-compose.staging.yml logs -f

# Stop staging when idle
docker compose -f docker-compose.yml -f docker-compose.staging.yml stop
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

**Deploy a working branch to staging:**

From any local working branch (`feat/...`, `refactor/...`, `fix/...`), push to the exact remote branch name `staging` (all lowercase, no prefix — `origin/staging`). If you enable the optional `systemd` auto-deploy timer (Section 7), that push triggers the staging deploy automatically:

```bash
git push --force-with-lease origin HEAD:staging
```

If you are not using the auto-deploy timer, pull and rebuild manually in the staging worktree:

```bash
cd ../health-coach-bot-staging
git fetch origin
git reset --hard origin/staging
docker compose -f docker-compose.yml -f docker-compose.staging.yml up -d --build
```

**Full teardown (leaves production untouched):**

```bash
cd ../health-coach-bot-staging
docker compose -f docker-compose.yml -f docker-compose.staging.yml down -v
tailscale funnel --https=443 --set-path /staging/oauth/callback off
cd ~/health-coach-bot
git worktree remove ../health-coach-bot-staging
```

---

## 7. Optional: Automatic Staging Deploy via `systemd` Timer

You can automate staging deploys **purely on the VPS** without adding GitHub Actions workflows, webhooks, secrets, or inbound SSH access to your repository.

### 7.1 How It Works & Security Properties

- **Outbound polling only:** A host-local `systemd` timer runs every 2 minutes and executes `git fetch origin staging`. No inbound ports or GitHub credentials/secrets are required.
- **No deploy infrastructure in Git:** The deploy script and `systemd` unit files live only on the VPS under `/usr/local/bin/` and `/etc/systemd/system/`.
- **Production branch guard:** The script explicitly refuses to run if `BRANCH` is set to `main` or `master`.
- **Safe execution:**
  - `flock` prevents overlapping runs if a Docker build takes longer than the timer interval.
  - Aborts immediately if tracked files in the staging worktree have uncommitted local edits.
  - Advances `HEAD` to `REMOTE_REF` before building so a broken commit fails once (logged + notified) without triggering an endless rebuild loop every 2 minutes.
  - Waits for `http://127.0.0.1:8081/healthz` to return HTTP `200` and runs `docker image prune -f` after success.
- **Safe Telegram notifications:** Reads `TELEGRAM_BOT_TOKEN` and `ADMIN_TELEGRAM_USER_ID` line-by-line from `.env.staging` (never executing `source`) and passes the bot API URL via `curl -K -` stdin so the bot token never appears in process listings (`ps`).

### 7.2 Prerequisites

1. The staging worktree exists with a valid `.env.staging` file (Sections 2–3).
2. You have sent at least one message (e.g., `/start`) to your staging bot on Telegram so Telegram permits the bot to message you.
3. Your Linux user belongs to the `docker` group (`groups | grep -w docker`).
4. Non-interactive `git fetch origin staging` works in `~/health-coach-bot-staging` (for public repositories, HTTPS remotes avoid SSH key prompts):
   ```bash
   cd ~/health-coach-bot-staging
   git remote -v
   git fetch origin staging
   ```

### 7.3 Install the Deploy Script

Create `/usr/local/bin/deploy-health-coach-staging.sh` on the VPS:

```bash
sudo tee /usr/local/bin/deploy-health-coach-staging.sh > /dev/null <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

# ======================== CONFIGURATION ========================
REPO_DIR="__REPO_DIR__"
REMOTE="origin"
BRANCH="staging"
COMPOSE_PROJECT="health-coach-staging"
HEALTHCHECK_URL="http://127.0.0.1:8081/healthz"
HEALTHCHECK_TIMEOUT_SECONDS=60
LOCK_FILE="/tmp/health-coach-staging-deploy.lock"
# ==============================================================

log() {
  echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] $*"
}

# Read a single key from .env.staging safely without sourcing the file
read_env_value() {
  local key="$1"
  local file="$2"
  local val
  val="$(grep -E "^[[:space:]]*${key}=" "$file" | tail -n 1 | cut -d '=' -f 2- || true)"
  val="${val%$'\r'}"
  val="${val#\"}"
  val="${val%\"}"
  val="${val#\'}"
  val="${val%\'}"
  printf '%s' "$val"
}

notify_telegram() {
  local text="$1"
  local token chat_id
  token="$(read_env_value TELEGRAM_BOT_TOKEN "$REPO_DIR/.env.staging")"
  chat_id="$(read_env_value ADMIN_TELEGRAM_USER_ID "$REPO_DIR/.env.staging")"

  if [[ -z "$token" || -z "$chat_id" ]]; then
    log "WARN: TELEGRAM_BOT_TOKEN or ADMIN_TELEGRAM_USER_ID missing in .env.staging; skipping notification."
    return 0
  fi

  # Pass the URL via stdin (-K -) so the bot token never appears in process listings
  if ! printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$token" \
    | curl -fsS --max-time 10 -K - -X POST \
        --data-urlencode "chat_id=${chat_id}" \
        --data-urlencode "text=${text}" >/dev/null 2>&1; then
    log "WARN: Failed to send Telegram notification."
  fi
}

# Safety guardrail: never auto-deploy production branches
if [[ "$BRANCH" == "main" || "$BRANCH" == "master" ]]; then
  log "ERROR: BRANCH='$BRANCH' is blocked for safety."
  exit 1
fi

# Prevent overlapping runs if a build exceeds the timer interval
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  exit 0
fi

if [[ ! -d "$REPO_DIR" ]]; then
  log "ERROR: Directory not found: $REPO_DIR"
  exit 1
fi

if [[ ! -f "$REPO_DIR/.env.staging" ]]; then
  log "ERROR: Missing $REPO_DIR/.env.staging. Aborting deploy."
  exit 1
fi

cd "$REPO_DIR"

# Refuse to overwrite uncommitted local changes to tracked files on the VPS
if ! git diff --quiet || ! git diff --cached --quiet; then
  log "ERROR: Uncommitted local changes detected in $REPO_DIR. Aborting deploy."
  exit 1
fi

if ! git fetch --quiet --prune "$REMOTE" "$BRANCH"; then
  log "WARN: Could not fetch $REMOTE/$BRANCH."
  exit 0
fi

REMOTE_REF="$REMOTE/$BRANCH"
if ! git rev-parse --verify --quiet "$REMOTE_REF" >/dev/null; then
  exit 0
fi

LOCAL_SHA="$(git rev-parse HEAD)"
REMOTE_SHA="$(git rev-parse "$REMOTE_REF")"

# No new commit -> exit silently
if [[ "$LOCAL_SHA" == "$REMOTE_SHA" ]]; then
  exit 0
fi

START_SECONDS=$SECONDS
COMMIT_MSG="$(git log -1 --pretty='%h %s' "$REMOTE_REF")"
log "New revision detected on $REMOTE_REF: ${LOCAL_SHA:0:7} -> $COMMIT_MSG"

# Move staging branch to the remote tip (supports both normal pushes and force-pushes; preserves .env.staging)
git checkout -q -B "$BRANCH" "$REMOTE_REF"

log "Building and starting staging container..."
if ! docker compose \
  -p "$COMPOSE_PROJECT" \
  -f docker-compose.yml \
  -f docker-compose.staging.yml \
  up -d --build; then
  ELAPSED=$((SECONDS - START_SECONDS))
  log "ERROR: docker compose build/up failed."
  notify_telegram "$(printf '❌ Staging deploy failed during build (%ss)\nBranch: %s\nCommit: %s\nLogs: journalctl -u health-coach-staging-deploy.service -n 50' "$ELAPSED" "$BRANCH" "$COMMIT_MSG")"
  exit 1
fi

log "Waiting for healthcheck at $HEALTHCHECK_URL (up to ${HEALTHCHECK_TIMEOUT_SECONDS}s)..."
DEADLINE=$((SECONDS + HEALTHCHECK_TIMEOUT_SECONDS))
HEALTHY=0

while (( SECONDS < DEADLINE )); do
  if curl -fsS --max-time 3 "$HEALTHCHECK_URL" >/dev/null 2>&1; then
    HEALTHY=1
    break
  fi
  sleep 3
done

ELAPSED=$((SECONDS - START_SECONDS))

if (( HEALTHY == 1 )); then
  log "Staging deploy succeeded in ${ELAPSED}s ($COMMIT_MSG)."
  docker image prune -f >/dev/null 2>&1 || true
  notify_telegram "$(printf '✅ Staging deploy succeeded (%ss)\nBranch: %s\nCommit: %s' "$ELAPSED" "$BRANCH" "$COMMIT_MSG")"
  exit 0
else
  log "ERROR: Healthcheck timed out after ${HEALTHCHECK_TIMEOUT_SECONDS}s. Recent logs:"
  docker compose \
    -p "$COMPOSE_PROJECT" \
    -f docker-compose.yml \
    -f docker-compose.staging.yml \
    logs --tail=40
  notify_telegram "$(printf '❌ Staging deploy failed /healthz (%ss)\nBranch: %s\nCommit: %s\nLogs: journalctl -u health-coach-staging-deploy.service -n 50' "$ELAPSED" "$BRANCH" "$COMMIT_MSG")"
  exit 1
fi
EOF

sudo sed -i "s|__REPO_DIR__|$(realpath ~/health-coach-bot-staging)|g" /usr/local/bin/deploy-health-coach-staging.sh
sudo chmod 755 /usr/local/bin/deploy-health-coach-staging.sh
```

Verify that `REPO_DIR` was resolved properly:

```bash
grep '^REPO_DIR=' /usr/local/bin/deploy-health-coach-staging.sh
```

### 7.4 Create and Enable the `systemd` Units

```bash
sudo tee /etc/systemd/system/health-coach-staging-deploy.service > /dev/null <<EOF
[Unit]
Description=Auto-deploy Health Coach Bot (staging)
After=network-online.target docker.service
Wants=network-online.target
Requires=docker.service

[Service]
Type=oneshot
User=$(whoami)
ExecStart=/usr/local/bin/deploy-health-coach-staging.sh
EOF

sudo tee /etc/systemd/system/health-coach-staging-deploy.timer > /dev/null <<'EOF'
[Unit]
Description=Check for Health Coach Bot staging updates every 2 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=2min
Persistent=false

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now health-coach-staging-deploy.timer
systemctl list-timers health-coach-staging-deploy.timer
```

### 7.5 End-to-End Verification

From your dev machine, push a test commit or working branch to `origin/staging`:

```bash
git push --force-with-lease origin HEAD:staging
# or, when testing directly on staging:
git commit --allow-empty -m "chore: test staging auto-deploy"
git push origin staging
```

Wait up to 2 minutes (or run `sudo systemctl start health-coach-staging-deploy.service` on the VPS to trigger immediately) and confirm you receive:

```text
✅ Staging deploy succeeded (XXs)
Branch: staging
Commit: <sha> <message>
```

### 7.6 Day-to-Day Management & Uninstall

```bash
# View recent deploy logs
journalctl -u health-coach-staging-deploy.service -n 50 --no-pager

# Follow logs live
journalctl -u health-coach-staging-deploy.service -f

# Trigger an immediate check without waiting 2 minutes
sudo systemctl start health-coach-staging-deploy.service

# Pause auto-deploy temporarily
sudo systemctl disable --now health-coach-staging-deploy.timer

# Re-enable auto-deploy
sudo systemctl enable --now health-coach-staging-deploy.timer

# Remove auto-deploy completely (leaves the project and volumes untouched)
sudo systemctl disable --now health-coach-staging-deploy.timer
sudo rm -f /etc/systemd/system/health-coach-staging-deploy.{service,timer} \
           /usr/local/bin/deploy-health-coach-staging.sh
sudo systemctl daemon-reload
```

---

## 8. Branch Lifecycle & Worktree Maintenance

- **Two long-lived branches (`main` + `staging`):**
  - **`main`:** Always stable; deployed in the production checkout (`~/health-coach-bot`).
  - **`staging` (`origin/staging`):** Exact lowercase remote branch name (no prefix) used as the permanent development/pre-production branch, tracked by `../health-coach-bot-staging` and watched by the optional VPS auto-deploy script.
  - **Working branches:** Use any branch name locally (`feat/...`, `refactor/...`, `fix/...`). Pushing a working branch to `origin/staging` (`git push --force-with-lease origin HEAD:staging`) deploys it to staging without touching `main`.
- **What persists across deploys / resets:** Updating `origin/staging` inside `../health-coach-bot-staging` never removes or overwrites your staging configuration or infrastructure:
  - `.env.staging` (ignored by Git via `.env.*`)
  - The `health-coach-staging_health-coach-data` Docker volume
  - The Tailscale Funnel `/staging/oauth/callback` route
  - The Google Cloud OAuth **Authorized redirect URI**
- **Git worktree constraint (`main` in one place only):** Git does not allow checking out the same branch (`main`) in two worktrees simultaneously. Keep `~/health-coach-bot` on `main` and `../health-coach-bot-staging` on `staging`. If you ever need to inspect `main` inside the staging worktree without moving `staging`, use detached `HEAD`:
  ```bash
  cd ../health-coach-bot-staging
  git fetch origin
  git checkout --detach origin/main
  ```
- **Post-merge routine & cleanup:** After merging a tested working branch into `main`:
  ```bash
  # 1. Update production
  cd ~/health-coach-bot
  git pull
  docker compose up -d --build

  # 2. Realign origin/staging with main (run from your dev machine)
  git fetch origin
  git push --force-with-lease origin origin/main:staging

  # 3. On the VPS: stop staging when idle, prune deleted remote refs, and remove the merged local branch
  cd ../health-coach-bot-staging
  docker compose -f docker-compose.yml -f docker-compose.staging.yml stop
  git fetch origin --prune
  git branch -d <merged-branch>
  ```

---

## 9. Operational Notes

- **Real Google Health API v4 writes:** Staging connects to the real Google Health API (there is no dry-run mock layer). After saving test meals in staging, tap the post-save **Undo** button to remove them from your Google Health account.
- **Shared `GOOGLE_CLIENT_ID` revocation:** Do not run `/disconnect` or `/delete_data` on your admin account in staging unless testing with a separate Google account or OAuth client (see the revocation warning in Section 3).
- **Save RAM on small VPS instances:** Keep the staging container stopped (`docker compose ... stop`) whenever you are not actively testing a branch.

---

## 10. Staging & Auto-Deploy Troubleshooting

| Symptom | Cause | Resolution |
| --- | --- | --- |
| `ERROR: Uncommitted local changes detected` | Tracked files were edited directly inside the staging worktree | Inspect with `git status` / `git diff` in `~/health-coach-bot-staging` and commit, stash, or discard those edits. |
| `ERROR: Missing .env.staging` | Staging env file was removed or script points to the wrong `REPO_DIR` | Verify `grep '^REPO_DIR=' /usr/local/bin/deploy-health-coach-staging.sh` and recreate `.env.staging` with `chmod 600`. |
| Telegram deploy alert missing or `Failed to send Telegram notification` | Bot has never received `/start` from `ADMIN_TELEGRAM_USER_ID`, or token/ID in `.env.staging` is invalid | Send `/start` to the staging bot from the admin Telegram account and confirm `TELEGRAM_BOT_TOKEN` and `ADMIN_TELEGRAM_USER_ID`. |
| `WARN: Could not fetch origin/staging` | Network blip or SSH remote prompting for credentials non-interactively | Confirm network access and, for public repos, switch remote to HTTPS: `git remote set-url origin https://github.com/frbelotto/health-coach-bot.git`. |
| `ERROR: Healthcheck timed out after 60s` | Container failed to boot, crashed, or could not connect to SQLite/Telegram | Check `journalctl -u health-coach-staging-deploy.service -n 50 --no-pager` and `docker compose -f docker-compose.yml -f docker-compose.staging.yml logs --tail=80`. |
| Broken commit is not retried automatically | Intentional anti-loop behavior (`HEAD` already matches `origin/staging`) | Push a fix commit to `origin/staging`, or re-run manually after fixing with `docker compose -f docker-compose.yml -f docker-compose.staging.yml up -d --build`. |
| `409 Conflict` in staging logs | Staging reused production's `TELEGRAM_BOT_TOKEN` | Create a dedicated staging bot via `@BotFather` and update `TELEGRAM_BOT_TOKEN` in `.env.staging`. |
