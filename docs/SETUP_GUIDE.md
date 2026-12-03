# Guia Completo de Setup — Mini Health Coach

Este guia cobre toda a configuração do zero até o bot rodando com segurança na **Oracle Cloud Always Free VPS**.

---

## 1. Bot do Telegram (`@BotFather`)

1. No Telegram, abra **@BotFather** e envie `/newbot`.
2. Escolha nome e username (ex.: `MeuHealthCoachBot`) e guarde o `TELEGRAM_BOT_TOKEN`.
3. Descubra seu ID numérico enviando `/start` para **@userinfobot** — coloque o número em `ALLOWED_TELEGRAM_USER_ID`.

---

## 2. Chave da Gemini API (Google AI Studio — Free Tier)

1. Acesse [aistudio.google.com](https://aistudio.google.com/) com sua conta Google.
2. Vá em **Get API key → Create API key** (sem necessidade de cartão de crédito para o Free Tier).
3. Coloque a chave em `GEMINI_API_KEY`.
4. Os fallbacks padrão (`LLM_MODEL=google-gla:gemini-4-hydrogen` e `LLM_FALLBACK_MODELS=google-gla:gemini-3.8-flash,google-gla:gemini-3.5-flash-lite`) alternam automaticamente caso algum modelo atinja o limite diário gratuito (`429`).

---

## 3. Google Cloud OAuth 2.0 (Google Health API v4)

Referência oficial: https://developers.google.com/health/setup

1. No [Google Cloud Console](https://console.cloud.google.com/), crie ou selecione um projeto.
2. Ative a **Google Health API** (`health.googleapis.com`).
3. Em **Google Auth Platform → Audience / OAuth consent screen**:
   - Tipo: **External** (modo **Testing**).
   - Adicione o seu e-mail `@gmail.com` em **Test users**.
4. Em **Data Access (Scopes)**, adicione:
   - `https://www.googleapis.com/auth/googlehealth.nutrition.writeonly`
   - `https://www.googleapis.com/auth/googlehealth.nutrition.readonly`
   - `https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly`
   - `https://www.googleapis.com/auth/googlehealth.sleep.readonly`
5. Em **Clients → Create Client → Web application**:
   - Adicione em **Authorized redirect URIs**:
     - `https://<SEU-HOST-TAILSCALE>.ts.net/oauth/callback` (recomendado)
     - ou `http://127.0.0.1:8080/oauth/callback` (para túnel SSH / fallback `/authcode`).
   - Copie `GOOGLE_CLIENT_ID` e `GOOGLE_CLIENT_SECRET` para o `.env`.

---

## 4. Oracle Cloud VPS + Docker + Tailscale (Zero Portas Públicas)

1. Na VPS Oracle (Ubuntu 22.04/24.04 ARM64 Ampere ou AMD64), instale Docker e Tailscale:
   ```bash
   curl -fsSL https://get.docker.com | sh
   sudo usermod -aG docker $USER
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up
   ```
2. Exponha a porta local `8080` **apenas para a sua rede privada Tailscale** com HTTPS automático:
   ```bash
   sudo tailscale serve --bg http://127.0.0.1:8080
   tailscale serve status
   ```
   Copie a URL `https://<nome-da-vps>.<tailnet>.ts.net` e preencha no `.env`:
   ```env
   PUBLIC_BASE_URL=https://<nome-da-vps>.<tailnet>.ts.net
   GOOGLE_REDIRECT_URI=https://<nome-da-vps>.<tailnet>.ts.net/oauth/callback
   ```
3. Clone este repositório privado na VPS (recomendado usar uma **Deploy Key SSH** somente leitura nas configurações do repositório no GitHub):
   ```bash
   git clone git@github.com:frbelotto/health-coach-bot.git
   cd health-coach-bot
   cp .env.example .env
   nano .env
   ```
4. *(Opcional recomendado)* Gere uma chave para criptografar o `refresh_token` no SQLite:
   ```bash
   python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
   Cole em `TOKEN_ENCRYPTION_KEY`.
5. Suba o container:
   ```bash
   docker compose up -d --build
   docker compose logs -f
   ```

---

## 5. Primeiro Login no iPhone

1. Instale o app **Tailscale** no iPhone e conecte na mesma conta.
2. Abra o seu bot no Telegram e envie `/start` e depois `/auth`.
3. Toque no link **Autorizar via Tailscale** → faça login no Google → pronto!
4. A cada 6 dias o bot envia um lembrete preventivo com o link de renovação em 1 toque (exigência do modo *Testing* de 7 dias no Google Cloud).
