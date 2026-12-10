# Complete Setup Guide — Mini Health Coach

This guide walks through setting up **Mini Health Coach** from scratch on a VPS (such as an **Oracle Cloud Always Free VPS**), preparing the host, the private **Tailscale** network, and the `.env` configuration file step by step.

---

## 1. VPS + Docker + Tailscale (Zero Public Ports)

1. Connect to your Ubuntu 22.04/24.04 VPS (ARM64 Ampere or AMD64) via SSH and install **Docker** and **Tailscale**:
   ```bash
   curl -fsSL https://get.docker.com | sh
   sudo usermod -aG docker $USER
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up
   ```
   *(Log out and log back in via SSH — or run `newgrp docker` — so the `docker` group takes effect without `sudo`.)*

2. When running `sudo tailscale up`, open the authentication link displayed in the terminal:
   - Click **Sign in with Google** (recommended: use the same `@gmail.com` account you will connect to Google Health) or **Sign in with GitHub**.
   - Click **Connect** to authorize the VPS in your *tailnet*.

3. Expose local port `8080` **only to your private Tailscale network** with automatic HTTPS:
   ```bash
   sudo tailscale serve --bg http://127.0.0.1:8080
   ```
   - **First time using Tailscale Serve?** If the command prints a link asking you to enable HTTPS, open `https://login.tailscale.com/admin/dns`, click **Enable HTTPS**, and re-run the command above.

4. Verify and record your private Tailscale URL:
   ```bash
   tailscale serve status
   ```
   You will see a URL in the format: `https://<vps-name>.<your-tailnet>.ts.net`.

---

## 2. Clone the Repository and Configure `.env`

1. Clone the public repository over HTTPS and copy `.env.example`:
   ```bash
   git clone https://github.com/frbelotto/health-coach-bot.git
   cd health-coach-bot
   cp .env.example .env
   ```

   <details>
   <summary>Optional: Using a read-only SSH Deploy Key (for private forks)</summary>

   If you maintain a private fork, generate a dedicated read-only SSH Deploy Key on the VPS:
   ```bash
   ssh-keygen -t ed25519 -C "vps-health-coach" -f ~/.ssh/id_ed25519_health_coach -N ""
   cat ~/.ssh/id_ed25519_health_coach.pub
   ```
   In GitHub, open your fork's **Settings → Deploy keys → Add deploy key**, paste the single-line public key (`ssh-ed25519 ...`), and leave **Allow write access** unchecked. Then configure `~/.ssh/config`:
   ```bash
   cat << 'EOF' >> ~/.ssh/config
   Host github-health-coach
     HostName github.com
     User git
     IdentityFile ~/.ssh/id_ed25519_health_coach
     IdentitiesOnly yes
   EOF
   chmod 600 ~/.ssh/config

   git clone git@github-health-coach:<your-user>/health-coach-bot.git
   cd health-coach-bot
   cp .env.example .env
   ```
   </details>

2. Generate a **Fernet encryption key** (`TOKEN_ENCRYPTION_KEY`) to encrypt stored OAuth refresh tokens at rest in SQLite:
   ```bash
   python3 -c "import os, base64; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
   ```
   *(If `TOKEN_ENCRYPTION_KEY` is left empty, tokens are stored unencrypted; setting a Fernet key is strongly recommended for production deployments. Keep a backup of this key — losing it requires re-authenticating via `/auth`.)*

3. Open `.env` (`nano .env`) and set the Tailscale URL from Step 1 and your encryption key:
   ```env
   PUBLIC_BASE_URL=https://<vps-name>.<your-tailnet>.ts.net
   GOOGLE_REDIRECT_URI=https://<vps-name>.<your-tailnet>.ts.net/oauth/callback
   TOKEN_ENCRYPTION_KEY=<paste-generated-fernet-key>
   ```
   - Language and timezone are **not** set in `.env` — you will configure them interactively on your first Telegram message.

---

## 3. Telegram Bot (`@BotFather` + `@userinfobot`)

1. On Telegram, open **@BotFather**, send `/newbot`, choose a display name and username (e.g., `MyHealthCoachBot`), and copy the generated bot token.
2. Open **@userinfobot** and send `/start` to obtain your numeric Telegram user ID.
3. Add both to `.env`:
   ```env
   TELEGRAM_BOT_TOKEN=<botfather-token>
   ALLOWED_TELEGRAM_USER_ID=<your-numeric-id>
   ```
   Only `ALLOWED_TELEGRAM_USER_ID` is permitted to interact with the bot; all other Telegram users are silently ignored.

---

## 4. AI Provider & Model Tiers (Provider-Agnostic)

Mini Health Coach routes AI tasks across **three logical model tiers** (`ModelRole`) to balance speed, reasoning quality, and Free Tier quota usage:

- **`LLM_MODEL` (`DEFAULT` tier):** Meal analysis/refinement (`analyze_new_meal`, `refine_meal`).
- **`LLM_FAST_MODEL` (`FAST` tier, optional):** High-frequency lightweight tasks (intent routing, `/today` summary formatting, onboarding language/timezone parsing, and one-time onboarding catalog translation). Inherits `LLM_MODEL` if left empty.
- **`LLM_COACH_MODEL` (`COACH` tier, optional):** Health Coach Q&A and `/summary` tool-calling agent. Inherits `LLM_MODEL` if left empty.
- **`LLM_FALLBACK_MODELS`:** Ordered comma-separated list of fallback models tried automatically on `429` rate limits, quota exhaustion, or transient provider API errors.

> **Multimodal & Capability Warning:**
> Make sure the models you assign support the capabilities required by your workflows:
> - **Structured Output** (`FAST` & `DEFAULT` tiers) — required for intent routing, meal parsing, and onboarding translation.
> - **Tool Calling** (`COACH` tier) — required for Google Health data queries and profile tools.
> - **Vision (`image/jpeg`)** (`DEFAULT` tier) — required if you send meal photos.
> - **Native Audio (`audio/ogg`)** (`FAST`, `DEFAULT`, & `COACH` tiers) — required if you send Telegram voice/audio notes.
>
> Text-only models and providers (such as many **Groq** or local **Ollama** models) cannot process meal photos or `.ogg` voice notes directly. At startup, the bot also validates that all configured `<provider>:<model>` IDs have installed SDKs and credentials before polling Telegram; runtime capability errors are caught safely per message without corrupting drafts.

### Default Example: Google Gemini (Google AI Studio — Free Tier)

1. Sign in at [aistudio.google.com](https://aistudio.google.com/) with your Google account.
2. Go to **Get API key → Create API key** (no credit card is required for the Free Tier).
3. Add the key and the default 3-tier Gemini configuration to `.env`:
   ```env
   GEMINI_API_KEY=<your-ai-studio-key>
   LLM_MODEL=google:gemini-3.8-flash
   LLM_FAST_MODEL=google:gemini-3.5-flash-lite
   LLM_COACH_MODEL=google:gemini-4-hydrogen
   LLM_FALLBACK_MODELS=google:gemini-3.8-flash,google:gemini-3.5-flash-lite,google:gemini-4-hydrogen
   ```
   *(You can use `GEMINI_API_KEY` or `GOOGLE_API_KEY`, not both; `.env.example` defaults to `GEMINI_API_KEY`.)*

### Alternative Supported Providers

Because `Settings` loads the documented provider credentials and endpoints from `.env` via explicit typed `Settings` fields (`SecretStr` for API keys and `str` for base URLs, without `python-dotenv`) and exports them on demand, simply set the standard environment variable for your chosen provider and update `LLM_*` using `<provider>:<model>` syntax:

- **OpenAI:**
  ```env
  OPENAI_API_KEY=<your-openai-key>
  LLM_MODEL=openai:gpt-4o
  LLM_FAST_MODEL=openai:gpt-4o-mini
  LLM_COACH_MODEL=openai:gpt-4o
  LLM_FALLBACK_MODELS=
  ```
- **Anthropic:**
  ```env
  ANTHROPIC_API_KEY=<your-anthropic-key>
  LLM_MODEL=anthropic:claude-sonnet-4-5
  LLM_FAST_MODEL=anthropic:claude-haiku-4-5
  LLM_COACH_MODEL=anthropic:claude-sonnet-4-5
  LLM_FALLBACK_MODELS=
  ```
- **OpenRouter:** *(uses `openrouter:<upstream-provider>/<model>`)*
  ```env
  OPENROUTER_API_KEY=<your-openrouter-key>
  LLM_MODEL=openrouter:google/gemini-2.5-flash
  LLM_FAST_MODEL=openrouter:google/gemini-2.5-flash-lite
  LLM_COACH_MODEL=openrouter:anthropic/claude-sonnet-4.5
  LLM_FALLBACK_MODELS=
  ```
- **Groq:**
  ```env
  GROQ_API_KEY=<your-groq-key>
  LLM_MODEL=groq:llama-3.3-70b-versatile
  LLM_FAST_MODEL=groq:llama-3.1-8b-instant
  LLM_COACH_MODEL=groq:llama-3.3-70b-versatile
  LLM_FALLBACK_MODELS=
  ```
- **Mistral:**
  ```env
  MISTRAL_API_KEY=<your-mistral-key>
  LLM_MODEL=mistral:mistral-large-latest
  LLM_FAST_MODEL=mistral:mistral-small-latest
  LLM_COACH_MODEL=mistral:mistral-large-latest
  LLM_FALLBACK_MODELS=
  ```
- **Ollama & OpenAI-Compatible Endpoints (vLLM, LiteLLM, LM Studio, DeepSeek):**
  ```env
  # Ollama (local or Tailnet server)
  OLLAMA_BASE_URL=http://127.0.0.1:11434/v1
  LLM_MODEL=ollama:qwen2.5:14b
  LLM_FAST_MODEL=
  LLM_COACH_MODEL=
  LLM_FALLBACK_MODELS=
  ```
  For custom OpenAI-compatible gateways or DeepSeek, set `OPENAI_BASE_URL` (with `OPENAI_API_KEY` if required) using `openai:<model>`, or `DEEPSEEK_API_KEY` using `deepseek:<model>`.

---

## 5. Google Cloud OAuth 2.0 (Google Health API v4)

Official reference: https://developers.google.com/health/setup

> **Quick shortcut:** The official setup page includes a guided **Enable the API and get an OAuth 2.0 Client ID** button (when asked *"Where are you calling from?"*, select **Web Server** and then adjust the Redirect URI). If you prefer configuring it manually in the Google Cloud Console, follow the steps below:

1. **Create or select a project and enable the API:**
   - Open: https://console.developers.google.com/apis/library/health.googleapis.com
   - Select (or create) your project at the top and click **Enable**.

2. **Configure Google Auth Platform and create the OAuth Client:**
   - Open: https://console.developers.google.com/apis/credentials
   - Click **+ Create Credentials → OAuth client ID**.
   - If prompted with *"Google Auth Platform not configured yet"*, click **Get Started**:
     - **App Information:** enter an app name (e.g., `Mini Health Coach`) and select your support email.
     - **Audience:** select **External** → **Next**.
     - **Contact Information:** enter your email → **Next**.
     - Accept the terms → **Create**.
   - Click **Create OAuth client**:
     - **Application type:** `Web application`
     - **Authorized redirect URIs:** add `https://<vps-name>.<your-tailnet>.ts.net/oauth/callback` *(and optionally `http://127.0.0.1:8080/oauth/callback` for local SSH-tunnel testing)*
     - Click **Create** and **immediately copy** the `Client ID` and `Client Secret` into `.env` *(Google does not show the secret again after closing the dialog)*:
       ```env
       GOOGLE_CLIENT_ID=<your-client-id>.apps.googleusercontent.com
       GOOGLE_CLIENT_SECRET=<your-client-secret>
       ```

3. **Add yourself as a Test User (required while in Testing mode):**
   - Open: https://console.developers.google.com/auth/audience
   - Confirm **Publishing status = Testing** and **User type = External**.
   - Under **Test users**, click **+ Add users**, enter your `@gmail.com` address, and click **Save**.

4. **Add the 5 Google Health API scopes:**
   - Open: https://console.developers.google.com/auth/scopes
   - Click **Add or remove scopes**, filter the **API** column by `Google Health API`, and select:
     - `https://www.googleapis.com/auth/googlehealth.nutrition.writeonly`
     - `https://www.googleapis.com/auth/googlehealth.nutrition.readonly`
     - `https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly`
     - `https://www.googleapis.com/auth/googlehealth.sleep.readonly`
     - `https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly` *(optional for body composition, resting heart rate, HRV, and VO2 max; if omitted, the bot degrades gracefully without those metrics)*
   - Click **Update** and then **Save**.

---

## 6. Start the Bot and Complete First Login

1. On the VPS, inside the `health-coach-bot` directory, build and start the container:
   ```bash
   docker compose up -d --build
   docker compose logs -f
   ```

2. Confirm the local OAuth/health server responds:
   ```bash
   curl http://127.0.0.1:8080/healthz
   ```
   Expected output: `{"status":"ok"}`.

3. On your **phone** (e.g., iPhone or Android):
   - Install the **Tailscale** app and sign in with the **same Tailscale account** used in Step 1.
   - Open your bot in Telegram and send any first message (e.g., `/start`). The bot will reply in English asking for your preferred language and city/timezone (for example, `"Portuguese (Brazil), São Paulo"`).
   - Confirm the detected language, IANA timezone, and local time. Once setup finishes, run `/auth`, tap **Authorize via Tailscale**, sign in with your Google account, and grant permissions.
   - *(Need to reset language or timezone later? Run `docker compose exec health-coach rm /app/data/i18n/config.json && docker compose restart` — the bot will run onboarding again without losing your SQLite data or OAuth tokens.)*

4. While your Google Cloud app remains in *Testing* mode, the bot proactively sends a 1-tap renewal reminder on the **6th day** before the 7-day OAuth refresh token expires.

---

## 7. Updating the Bot

Whenever you pull new updates from the repository:
```bash
cd ~/health-coach-bot
git pull
docker compose up -d --build
```

---

## 8. Optional: Migrating OAuth to "In Production" (Avoid 7-Day Expiration)

While a Google Cloud OAuth app is in **Testing** mode, its `refresh_token` automatically expires after **7 days** (official reference: https://developers.google.com/health/setup).

Once you have verified that everything works, you can eliminate the 7-day expiration **without paid verification/audit**, because unverified apps in *In Production* mode continue working for up to **100 users** for free:

1. Open the **Audience** page of your Google Cloud project: https://console.developers.google.com/auth/audience
2. Under **Publishing status**, click **Publish App** and confirm moving from **Testing** to **In Production** *(you do not need to submit the app for verification since it is strictly for personal use)*.
3. In Telegram, send `/auth` **one last time** and complete the login:
   - Because the app is unverified, Google will display *"Google hasn't verified this app"*.
   - Tap **Advanced → Go to \<your-app-name\> (unsafe)** and grant the requested permissions.
4. From this point on, the new `refresh_token` issued in **In Production** mode **does not expire every 7 days** — it remains valid continuously as long as the bot is in use (it only expires after ~6 months of inactivity or if you manually revoke access in your Google Account).
