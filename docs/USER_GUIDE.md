<!-- Generated from app/guide/templates/guide.json + live code registries. Run: uv run python -m app.guide.build --sync-markdown -->
# User Guide — Mini Health Coach

Personal onboarding guide: 3-step setup, everyday logging, and privacy controls

> **Important — Informational Wellness Tracker (Not Medical Advice):** Mini Health Coach helps you log meals, hydration, and daily wellness metrics with Google Health. It is **not** a medical device and does not provide medical advice, diagnoses, or treatment.

---

## 1. How Access Works (Invite-Only & BYOK)

- **Invite-only access:** You do **not** need Tailscale or any VPN installed on your phone. Open the single-use Telegram invite link (`t.me/<bot>?start=inv_...`) shared with you (valid for **7 days**) and tap **Start**.
- **Bring Your Own Key (BYOK):** Instead of sharing a central AI quota, each user connects their own AI provider API key (for example, a **free-tier Google Gemini** key). Your key is encrypted at rest and used strictly for your requests.

---

## 2. First-Time Setup (3 Quick Steps)

When you join for the first time, the bot guides you through 3 quick setup steps:

### Step 1 — Connect Your AI Provider (/llm)

Choose one of the allowlisted cloud providers below and paste your API key into Telegram chat:

| Provider | Where to Get Key | Preset Models (Default / Coach) |
| --- | --- | --- |
| **Google Gemini (Free Tier)** | Get a free API key at [aistudio.google.com](https://aistudio.google.com) | `gemini-3.8-flash` / `gemini-4-hydrogen` |
| **OpenAI** | [platform.openai.com](https://platform.openai.com) | `gpt-4o` |
| **Anthropic** | [console.anthropic.com](https://console.anthropic.com) | `claude-sonnet-4-5` |
| **OpenRouter** | [openrouter.ai/keys](https://openrouter.ai/keys) | `google/gemini-2.5-flash` / `anthropic/claude-sonnet-4.5` |
| **Groq** | [console.groq.com](https://console.groq.com) | `llama-3.3-70b-versatile` |
| **Mistral** | [console.mistral.ai](https://console.mistral.ai) | `mistral-large-latest` |

1. **Google Gemini (Free Tier) tip:** Sign in at [aistudio.google.com](https://aistudio.google.com/), click **Get API key → Create API key** (no credit card required for the Free Tier), and copy the key.
2. **Automatic secret cleanup:** Paste your API key in Telegram — the bot **deletes your message immediately** from chat history, validates the key with the provider, and stores it encrypted.
3. **Optional model tuning:** Run `/llm` → **Customize Models** anytime to adjust `DEFAULT`, `FAST`, `COACH`, or `FALLBACKS`, or reset to provider defaults.

> **Model Capabilities Note (Photos & Voice Notes):** Meal photo analysis requires **Vision** (`image/jpeg`), and voice notes require **Native Audio** (`audio/ogg`). Preset Google Gemini, OpenAI, and Anthropic models support these out of the box; text-only models (e.g., some Groq models) work for text chat and `/summary` but cannot analyze photos or voice notes.

### Step 2 — Choose Language & Timezone

1. Send your preferred **language** and **city or timezone** in natural language — for example: `"English, New York"`, `"Português do Brasil, São Paulo"`, or `"Español, Madrid"`.
2. Review the confirmation card (`ZoneInfo` timezone and current local time) and tap **Confirm**.
3. The bot translates buttons, menus, and `/` command descriptions into your language automatically.

### Step 3 — Connect Google Health (/auth)

1. Ensure your Google account has already signed in to the **Google Health mobile app** or completed Google Health onboarding at [developers.google.com/health/setup](https://developers.google.com/health/setup).
2. Run `/auth`, read and accept the **Privacy & Non-Medical Notice**, then tap **Authorize with Google** and sign in with the Google account linked to your **Google Health** data.
3. If you see Google's **"Google hasn't verified this app"** screen (expected for private groups), tap **Advanced → Go to ... (unsafe)** and grant the requested permissions.
4. Once redirected to the confirmation page, you can close the browser tab — the bot messages you in Telegram as soon as the connection is verified.

> **Account Not Linked Error (ACCOUNT_NOT_LINKED):** Your Google account must complete Google Health onboarding ([developers.google.com/health/setup](https://developers.google.com/health/setup)) before connecting. If Google reports `ACCOUNT_NOT_LINKED`, the bot revokes the temporary token immediately, stores nothing, and sends you the link to finish setup first.

---

## 3. Everyday Usage

### Logging Meals & Hydration

Send any of the following directly in Telegram chat:

- **Meal photo** (optionally with a caption like `"ate half of this"` or `"dinner at 20:15"`).
- **Nutrition label photo** (mentioning how much of the package you consumed).
- **Voice or audio note** describing what you ate or drank.
- **Text message** (e.g., `"2 scrambled eggs, 1 slice whole-wheat toast, black coffee, 500ml water"`).

The bot replies with an interactive preview (calories, protein, carbs, fat, hydration, and a personalized **Coach tip**):

- **Save to Google Health:** Writes entries to Google Health, shows updated daily totals, and provides an **Undo** button (available for **7 days**; tapping **Undo** after it has already been undone or expired displays a clear expiration notice without modifying Google Health).
- **Group into 1 entry / Split items:** Toggle between saving one combined meal or separate items.
- **Refine before saving:** Send a follow-up text or voice note (e.g., `"make it 150g instead"` or `"lunch at 13:00"`) to update the preview.
- **Cancel:** Discards the draft and its temporary data immediately.

### Barcode Lookup (/barcode)

1. Run `/barcode` and send a clear photo of a product barcode (or send it as an uncompressed **File/Document**), optionally including your portion in the caption (e.g., `"200g"` or `"half the bottle"`).
2. The bot decodes the barcode locally and queries **Open Food Facts** (`0` AI calls when no scaling text is needed; `1` AI call only when scaling a natural-language portion).

### Instant Daily Summary (/today — 0 AI Calls)

Run `/today` anytime for a fast, deterministic breakdown of today's:

- **Nutrition & Hydration:** Calories, protein, carbs, fat, fiber, sugar, saturated fat, sodium, and water intake.
- **Energy & Activity:** Total & active calories burned, net calorie balance, steps, Active Zone Minutes, and sedentary time.
- **Sleep:** Duration, bedtime/wake time, and sleep efficiency.
- **Workouts:** Duration, calories, distance, average HR, and Active Zone Minutes.
- **Body & Recovery:** Weight, body fat, BMI, resting HR, HRV, and VO2 max (shown when available).

### Health Coach Chat & Weekly Summary (/summary)

- **Ask anything in chat:** Ask questions about your meals, macros, workouts, sleep trends, or goals (e.g., `"How much protein do I still need today?"` or `"Compare my sleep this week vs last week"`).
- **Update your Coach profile naturally:** Tell the bot your goals, dietary preferences, or restrictions in chat (e.g., `"My goal is body recomposition, I'm lactose intolerant"`), and it remembers them for future tips and coaching.
- **On-demand 7-day report (`/summary`):** Generates a comprehensive 7-day coaching summary in a single AI request.

---

## 4. Available User Commands

Access these commands anytime from the Telegram menu:

| Command | Description |
| --- | --- |
| `/start` | Show welcome message and available commands |
| `/barcode` | Scan a product barcode via Open Food Facts |
| `/today` | Show today's health summary |
| `/summary` | Generate a 7-day Coach health analysis |
| `/profile` | View Coach profile and account settings |
| `/llm` | Configure your AI provider and API key (BYOK) |
| `/auth` | Connect or renew Google Health access |
| `/disconnect` | Disconnect Google Health and revoke token |
| `/delete_data` | Delete all your personal data from the bot |

---

## 5. Account Customization & Privacy

Run `/profile` to view your Coach profile and manage your account settings:

- **Language & Timezone:** Switch your UI language or `ZoneInfo` timezone anytime.
- **AI Provider (`/llm`):** Change provider, rotate your API key, customize model tiers, or remove your key.
- **Weekly Summary (Opt-In):** Automatic weekly summaries are **OFF by default**. Tap **Weekly Schedule** in `/profile`, pick your weekday, and tap a preset hour or send an exact `HH:MM` time in your local timezone. Pause or resume anytime with **Weekly Summary: ON/OFF**.
- **Clear Coach Profile:** Run `/profile clear` to erase your saved goals, preferences, and notes.

### Privacy & Data Autonomy (/disconnect & /delete_data)

You are always in control of your data:

- **`/disconnect`:** Revokes and deletes your Google Health OAuth tokens while keeping your `/profile`, `/llm` key, and bot access intact (reconnect anytime with `/auth`).
- **`/delete_data`:** Asks for confirmation, then permanently revokes Google OAuth tokens and deletes your BYOK AI key, profile, drafts, undo history, any legacy cached media, and chat history (offboarding member access until a new invite link is issued).

---

## 6. Troubleshooting & FAQ

| Issue | What to Do |
| --- | --- |
| Bot does not reply to `/start` | Access is invite-only. Ask the group administrator for a new single-use invite link (`t.me/<bot>?start=inv_...`). |
| "Your AI API key was rejected" | Your API key is invalid, expired, or revoked. Run `/llm` to update it. |
| "Temporary AI issue" (`503` / `429`) | Your AI provider is temporarily busy. The bot saves your request and retries automatically (`2m → 5m → 15m → 30m → 60m`), or you can tap **Try again now** / **Cancel retry**. |
| `ACCOUNT_NOT_LINKED` during `/auth` | Your Google account has not completed Google Health onboarding yet. Open the setup link sent by the bot ([developers.google.com/health/setup](https://developers.google.com/health/setup)), finish onboarding, and run `/auth` again. |
| OAuth session expired (*Testing* mode) | If the server uses Google Cloud *Testing* mode, tokens expire every 7 days. Tap the renewal reminder link or run `/auth`. |
| Barcode not detected | Take a well-lit photo with the barcode flat, or send the photo as an uncompressed **File/Document**. |
