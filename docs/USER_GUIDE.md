# User Guide — Mini Health Coach

Welcome to **Mini Health Coach**, your private Telegram assistant for logging meals and hydration, checking daily Google Health metrics, and receiving personalized coaching based on your own health data.

> **Important:** Mini Health Coach is an informational wellness tracker — it is **not** a medical device and does not provide medical advice or diagnoses.

---

## 1. How Access Works (Invite-Only & BYOK)

- **Invite-only:** To join, open the single-use Telegram invite link (`t.me/<bot>?start=inv_...`) sent by your group administrator and tap **Start**.
- **Bring Your Own Key (BYOK):** Instead of sharing a central AI quota, each user connects their own AI API key (for example, a **free-tier Google Gemini** key). Your key is encrypted at rest and used only for your requests.

---

## 2. First-Time Setup (3 Steps)

When you join for the first time, the bot guides you through 3 quick setup steps:

### Step 1 — Connect Your AI Provider (`/llm`)
1. Choose a provider from the inline buttons (recommended for beginners: **Google Gemini (Free Tier)**):
   - **Google Gemini (Free Tier):** Sign in at [aistudio.google.com](https://aistudio.google.com/), click **Get API key → Create API key** (no credit card required for the Free Tier), and copy the key.
   - **Other supported providers:** OpenAI ([platform.openai.com](https://platform.openai.com)), Anthropic ([console.anthropic.com](https://console.anthropic.com)), OpenRouter ([openrouter.ai/keys](https://openrouter.ai/keys)), Groq ([console.groq.com](https://console.groq.com)), and Mistral ([console.mistral.ai](https://console.mistral.ai)).
2. Paste your API key into the Telegram chat.
   - The bot **deletes your message immediately** from chat history, validates the key with the provider, and stores it encrypted.
3. You can optionally customize your `DEFAULT`, `FAST`, `COACH`, and fallback models anytime by running `/llm` → **Customize Models**, or reset to provider defaults.

> **Model Capabilities Note:** Meal photo analysis requires **Vision** (`image/jpeg`), and voice notes require **Native Audio** (`audio/ogg`). Preset Gemini, OpenAI, and Anthropic models support these out of the box; text-only models (e.g., some Groq models) work for text chat and `/summary` but cannot analyze photos or voice notes.

### Step 2 — Choose Language & Timezone
1. Send your preferred **language** and **city/timezone** in natural language — for example:
   - *"English, New York"*
   - *"Português do Brasil, São Paulo"*
   - *"Español, Madrid"*
2. Review the confirmation card and tap **Confirm**.
3. The bot translates all buttons, menus, and `/` command descriptions into your language automatically.

### Step 3 — Connect Google Health (`/auth`)
1. Make sure your Google account has already signed in to the **Google Health mobile app** (or completed Google Health onboarding at https://developers.google.com/health/setup).
2. Run `/auth`.
3. Read and accept the **Privacy & Non-Medical Notice**.
4. Tap **Authorize with Google** and sign in with the Google account linked to your **Google Health** data.
   - If you see Google's *"Google hasn't verified this app"* screen (normal for private groups under 100 users), tap **Advanced → Go to ... (unsafe)** and grant the requested permissions.
   - Once redirected to the confirmation page, you can close the browser tab — the bot will message you in Telegram as soon as the connection is verified.

> **Account Not Linked Error (`ACCOUNT_NOT_LINKED`):** Your Google account must have completed Google Health onboarding in the Google Health mobile app (see https://developers.google.com/health/setup) before connecting. If Google reports `ACCOUNT_NOT_LINKED`, the bot revokes the temporary token immediately, stores nothing, and sends you the link to finish linking your Google Health account first.

---

## 3. Everyday Usage

### Logging Meals & Hydration
Send any of the following directly in chat:
- **Meal photo** (optionally with a caption like *"ate half of this"* or *"dinner at 20:15"*).
- **Nutrition label photo** (with how much of the package you consumed).
- **Voice or audio note** describing what you ate or drank.
- **Text message** (e.g., *"2 scrambled eggs, 1 slice whole-wheat toast, black coffee, 500ml water"*).

The bot replies with an **interactive preview** (calories, protein, carbs, fat, hydration, and a personalized **Coach tip**):
- **Save to Google Health:** Writes the entries to your Google Health account and shows your updated daily totals plus an **Undo** button (available during the configured retention window, 7 days by default; tapping **Undo** after it has already been undone or expired displays a clear expiration notice without modifying Google Health).
- **Group into 1 entry / Split items:** Toggle between saving a single combined meal or separate items.
- **Refine before saving:** Send a follow-up text or voice note (e.g., *"make it 150g instead"* or *"lunch at 13:00"*) to update the preview.
- **Cancel:** Discards the draft and its temporary data immediately.

### Barcode Lookup (`/barcode`)
1. Run `/barcode` and send a clear photo of a product barcode (or send it as an uncompressed **File/Document**).
2. You can include your portion in the photo caption (e.g., *"200g"* or *"half the bottle"*).
3. The bot decodes the barcode locally and queries **Open Food Facts** (**0 AI calls** when no scaling text is needed; **1 AI call** only if you ask it to scale a natural-language portion).

### Instant Daily Summary (`/today` — 0 AI Calls)
Run `/today` anytime for a fast, deterministic breakdown of today's:
- **Nutrition** (calories, protein, carbs, fat, fiber, sugar, saturated fat, sodium) & **Hydration**
- **Energy & Activity** (total & active calories burned, net calorie balance, steps, Active Zone Minutes, sedentary time)
- **Sleep** (duration, bedtime/wake time, sleep efficiency)
- **Workouts** (duration, calories, distance, average HR, AZM)
- **Body & Recovery** (weight, body fat, BMI, resting HR, HRV, VO2 max — shown when available)

### Health Coach Chat & Weekly Summary (`/summary`)
- **Ask anything in chat:** Ask questions about your meals, macros, workouts, sleep trends, or goals (e.g., *"How much protein do I still need today?"* or *"Compare my sleep this week vs last week"*).
- **Update your Coach profile naturally:** Tell the bot your goals, preferences, or restrictions in chat (e.g., *"My goal is body recomposition, I'm lactose intolerant"*), and it remembers them for future tips and coaching.
- **On-demand 7-day report (`/summary`):** Generates a comprehensive 7-day coaching summary in a single AI request.

---

## 4. Customizing Your Account (`/profile`)

Run `/profile` to view **Your Profile** (`Goal`, `Preferences`, `Restrictions`, `Routine & Training`, `Active Plan`, and `Notes`) and manage your account settings:
- **Coach Style (`🎭 Coach Style`):** Choose among 5 curated personas (**Gentle Nutritionist** default, **80/20 Strategist**, **Detailed Doctor**, **Toxic Friend**, **Honest Partner**) or write a **Custom Style** instruction (up to 300 characters, encrypted at rest). Switching persona automatically clears Coach chat memory so the new tone takes effect immediately. Inside this menu you can also independently toggle:
  - **7-Day Meal & Tip Memory** *(OFF by default, opt-in)*: injects a compact 7-day Google Health nutrition digest and your last 3–5 saved meal tips into meal analysis (and recent tips into Coach chat).
  - **HENI Life Impact** *(OFF by default, opt-in)*: displays an illustrative healthy-life minutes estimate (`+min` / `-min`, inspired by the University of Michigan HENI study) in meal previews (omitted for plain water and zero-AI `/barcode` previews).
- **Strategy & Plan (`🎯 Strategy & Plan`):** Evaluates your goal, timeline, and training routine against your last 30 days of real Google Health metrics and proposes concrete daily targets to save into your **Active Plan** after your confirmation in chat.
- **Language & Timezone:** Switch your UI language or `ZoneInfo` timezone anytime.
- **AI Provider (`/llm`):** Change provider, rotate your API key, customize model tiers, or remove your key.
- **Weekly Summary (Opt-In):** Automatic weekly summaries are **OFF by default** until you choose a schedule:
  1. Tap **Weekly Schedule** (or tap **Weekly Summary: OFF** when unconfigured).
  2. Pick your preferred **day of the week**.
  3. Tap a **preset hour** (e.g., `09:00`, `20:00`) or send an exact **`HH:MM`** time (e.g., `08:30` or `21:15`) in chat.
  4. Your schedule is saved in your local timezone and automatically enabled. You can pause or resume it anytime using the **Weekly Summary: ON/OFF** toggle without losing your chosen day and time.
- **Clear Personal Profile:** Run `/profile clear` to erase your saved personal profile fields (`Goal`, `Preferences`, `Restrictions`, `Routine & Training`, `Active Plan`, `Notes`) while preserving your **Coach Style** settings.
- **Cancel Active Prompts (`/cancel`):** Cancel an in-progress custom Coach Style prompt, weekly time entry, or admin `/announce` text input anytime.

---

## 5. Privacy & Data Autonomy (`/disconnect` & `/delete_data`)

You are always in control of your data:
- **`/disconnect`:** Revokes and deletes your Google Health OAuth tokens. Your `/profile`, `/llm` key, and bot access remain intact, and you can reconnect anytime with `/auth`.
- **`/delete_data`:** Asks for confirmation, then permanently:
  - Revokes and deletes your Google Health OAuth tokens
  - Deletes your BYOK AI key, profile, drafts, undo history, any legacy cached media, and chat history
  - Offboards member accounts from the bot (members will need a new `/invite` link from the admin to rejoin; for the group admin, personal data is wiped while preserving admin access)

---

## 6. Troubleshooting & FAQ

| Issue | What to Do |
| --- | --- |
| **Bot does not reply to `/start`** | Access is invite-only. Ask the group admin for a single-use `/invite` link (`t.me/<bot>?start=inv_...`). |
| **"Your AI API key was rejected"** | Your key is invalid, expired, or revoked. Run `/llm` to update it. |
| **"Temporary AI issue" (`503` / `429`)** | Your provider is temporarily busy. The bot saves your request and retries automatically (`2m → 5m → 15m → 30m → 60m`), or you can tap **Try again now** / **Cancel retry**. |
| **`ACCOUNT_NOT_LINKED` during `/auth`** | Your Google account hasn't completed Google Health onboarding yet. Open the link sent by the bot, finish Google Health setup, and run `/auth` again. |
| **OAuth session expired (`Testing` mode)** | If the server uses Google Cloud *Testing* mode, tokens expire every 7 days. Tap the renewal reminder link or run `/auth`. |
| **Barcode not detected** | Take a well-lit photo with the barcode flat, or send the photo as a **File/Document** (without Telegram compression). |

---

## 7. Administrator Commands

Group administrators have access to additional scoped commands:
- `/invite [--lang <locale>] [--no-guide] [label]` — Generate a single-use invite link (`MAX_USERS=100`) and localized onboarding guide.
- `/users` — List authorized users, roles, locales, and capacity.
- `/revoke <telegram_user_id>` — Revoke a member, revoke their Google token, and purge all their data.
- `/announce [text | status]` — Preview and broadcast an operational notice (translated once per recipient locale on confirm using the admin's BYOK key), delivering immediately during `09:00–18:00` local time, queueing off-hours recipients for `09:00` local, and enforcing a 24-hour anti-spam cooldown per user (`/announce status` shows queue and eligibility counts).
