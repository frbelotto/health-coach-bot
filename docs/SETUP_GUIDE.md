# Guia Completo de Setup — Mini Health Coach

Este guia segue a ordem mais prática do zero até o bot funcionando na **Oracle Cloud Always Free VPS**, preparando primeiro a VPS, a rede privada Tailscale e o arquivo `.env` para você ir colando cada chave assim que gerar.

---

## 1. Oracle Cloud VPS + Docker + Tailscale (Zero Portas Públicas)

1. Conecte-se por SSH na sua VPS Oracle (Ubuntu 22.04/24.04 ARM64 Ampere ou AMD64) e instale **Docker** e **Tailscale**:
   ```bash
   curl -fsSL https://get.docker.com | sh
   sudo usermod -aG docker $USER
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up
   ```
   *(Saia e entre novamente no SSH — ou rode `newgrp docker` — para aplicar o grupo `docker` sem precisar de `sudo`.)*

2. Ao rodar `sudo tailscale up`, abra o link exibido no navegador:
   - Clique em **Sign in with Google** (recomendado: use sua mesma conta `@gmail.com`) ou **Sign in with GitHub**.
   - Clique em **Connect** para autorizar a VPS na sua *tailnet*.

3. Exponha a porta local `8080` **somente para a sua rede privada Tailscale** com HTTPS automático:
   ```bash
   sudo tailscale serve --bg http://127.0.0.1:8080
   ```
   - **Primeira vez no Tailscale?** Se o comando exibir um link pedindo para ativar HTTPS, abra o link (`https://login.tailscale.com/admin/dns`), clique em **Enable HTTPS** e rode o comando novamente.

4. Verifique e anote a URL privada gerada pelo Tailscale:
   ```bash
   tailscale serve status
   ```
   Você verá algo no formato: `https://<nome-da-vps>.<seu-tailnet>.ts.net`.

---

## 2. Clonar o repositório na VPS e criar o `.env`

Como o repositório `frbelotto/health-coach-bot` é **privado**, gere uma **Deploy Key SSH** somente leitura na VPS:

1. Na VPS, gere a chave SSH:
   ```bash
   ssh-keygen -t ed25519 -C "oracle-vps-health-coach" -f ~/.ssh/id_ed25519_health_coach -N ""
   ```
   Depois exiba **somente** a chave pública:
   ```bash
   cat ~/.ssh/id_ed25519_health_coach.pub
   ```
2. No GitHub, abra `frbelotto/health-coach-bot` → **Settings → Deploy keys → Add deploy key**:
   - **Title:** `Oracle VPS`
   - **Key:** cole **apenas a linha única** que começa com `ssh-ed25519 AAAAC3Nza...` e termina com `oracle-vps-health-coach` (não copie o desenho nem o `SHA256:...`). Deixe *Allow write access* desmarcado.
3. Configure o SSH na VPS e clone o projeto:
   ```bash
   cat << 'EOF' >> ~/.ssh/config
   Host github-health-coach
     HostName github.com
     User git
     IdentityFile ~/.ssh/id_ed25519_health_coach
     IdentitiesOnly yes
   EOF
   chmod 600 ~/.ssh/config

   git clone git@github-health-coach:frbelotto/health-coach-bot.git
   cd health-coach-bot
   cp .env.example .env
   ```
4. *(Opcional recomendado)* Gere uma chave Fernet para criptografar o `refresh_token` salvo no SQLite (usando apenas Python padrão):
   ```bash
   python3 -c "import os, base64; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
   ```
5. Abra o `.env` (`nano .env`) e já preencha a URL do Tailscale obtida no Passo 1 e a chave Fernet:
   ```env
   PUBLIC_BASE_URL=https://<nome-da-vps>.<seu-tailnet>.ts.net
   GOOGLE_REDIRECT_URI=https://<nome-da-vps>.<seu-tailnet>.ts.net/oauth/callback
   TOKEN_ENCRYPTION_KEY=<cole-aqui-se-gerou>
   ```

---

## 3. Bot do Telegram (`@BotFather` + `@userinfobot`)

1. No Telegram, abra **@BotFather**, envie `/newbot`, escolha nome e username (ex.: `MeuHealthCoachBot`) e copie o token gerado.
2. Abra **@userinfobot** e envie `/start` para descobrir seu ID numérico do Telegram.
3. Cole ambos no `.env`:
   ```env
   TELEGRAM_BOT_TOKEN=<token-do-botfather>
   ALLOWED_TELEGRAM_USER_ID=<seu-id-numerico>
   ```

---

## 4. Chave da Gemini API (Google AI Studio — Free Tier)

1. Acesse [aistudio.google.com](https://aistudio.google.com/) com sua conta Google.
2. Vá em **Get API key → Create API key** (não precisa cadastrar cartão de crédito no Free Tier).
3. Cole a chave no `.env`:
   ```env
   GEMINI_API_KEY=<sua-chave-ai-studio>
   ```
4. Os fallbacks padrão (`LLM_MODEL=google:gemini-4-hydrogen` e `LLM_FALLBACK_MODELS=google:gemini-3.8-flash,google:gemini-3.5-flash-lite`) alternam automaticamente se algum modelo atingir o limite diário gratuito (`429`).

---

## 5. Google Cloud OAuth 2.0 (Google Health API v4)

Referência oficial: https://developers.google.com/health/setup

> **Atalho oficial:** na página https://developers.google.com/health/setup existe o botão guiado **Enable the API and get an OAuth 2.0 Client ID** (ao perguntar *"Where are you calling from?"*, selecione **Web Server** e depois ajuste a Redirect URI). Se preferir fazer manualmente no Console, siga os links diretos abaixo:

1. **Criar/selecionar projeto e ativar a API:**
   - Acesse diretamente: https://console.developers.google.com/apis/library/health.googleapis.com
   - Selecione (ou crie) seu projeto no topo e clique em **Ativar / Enable**.
2. **Configurar o Google Auth Platform e criar o Client OAuth:**
   - Acesse: https://console.developers.google.com/apis/credentials
   - Clique em **+ Create Credentials → OAuth client ID**.
   - Se aparecer *"Google Auth Platform not configured yet"*, clique em **Get Started**:
     - **App Information:** dê um nome (ex.: `Mini Health Coach`) e selecione seu e-mail de suporte.
     - **Audience:** selecione **External** → *Next*.
     - **Contact Information:** informe seu e-mail → *Next*.
     - Aceite os termos → **Create**.
   - Clique em **Create OAuth client**:
     - **Application type:** `Web application`
     - **Authorized redirect URIs:** adicione `https://<nome-da-vps>.<seu-tailnet>.ts.net/oauth/callback` *(e opcionalmente `http://127.0.0.1:8080/oauth/callback`)*
     - Clique em **Create** e **copie imediatamente** o `Client ID` e o `Client Secret` para o `.env` *(o Google não exibe o Secret novamente depois de fechar a janela)*:
       ```env
       GOOGLE_CLIENT_ID=<seu-client-id>.apps.googleusercontent.com
       GOOGLE_CLIENT_SECRET=<seu-client-secret>
       ```
3. **Adicionar você como Test user (obrigatório em modo Testing):**
   - Acesse diretamente: https://console.developers.google.com/auth/audience
   - Confirme *Publishing status = Testing* e *User type = External*.
   - Em **Test users**, clique em **+ Add users**, informe seu `@gmail.com` e clique em **Save**.
4. **Adicionar os 4 escopos da Google Health API:**
   - Acesse diretamente: https://console.developers.google.com/auth/scopes
   - Clique em **Add or remove scopes**, filtre na coluna **API** por `Google Health API` e marque:
     - `https://www.googleapis.com/auth/googlehealth.nutrition.writeonly`
     - `https://www.googleapis.com/auth/googlehealth.nutrition.readonly`
     - `https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly`
     - `https://www.googleapis.com/auth/googlehealth.sleep.readonly`
   - Clique em **Update** e depois em **Save**.

---

## 6. Subir o Bot e Fazer o Primeiro Login no iPhone

1. Na VPS, dentro da pasta `health-coach-bot`, suba o container:
   ```bash
   docker compose up -d --build
   docker compose logs -f
   ```
2. Confirme que o servidor local responde:
   ```bash
   curl http://127.0.0.1:8080/healthz
   ```
   Deve retornar `{"status":"ok"}`.
3. No **iPhone**:
   - Instale o app **Tailscale** na App Store e entre com a **mesma conta** usada no Passo 1.
   - Abra o seu bot no Telegram e envie `/start` e depois `/auth`.
   - Toque em **Autorizar via Tailscale** → faça login na sua conta Google → pronto!
4. A cada 6 dias o bot envia um lembrete preventivo com o link de renovação em 1 toque (por conta da expiração de 7 dias do modo *Testing* no Google Cloud).

---

## 7. Como atualizar o bot no futuro

Sempre que houver alterações no repositório:
```bash
cd ~/health-coach-bot
git pull
docker compose up -d --build
```

---

## 8. Opcional: Migrar o OAuth para "In Production" (evitar renovação a cada 7 dias)

Enquanto o projeto no Google Cloud permanece em **Testing**, o `refresh_token` expira automaticamente em **7 dias** (referência oficial: https://developers.google.com/health/setup).

Depois de validar que tudo está funcionando bem, você pode eliminar essa expiração semanal **sem precisar fazer auditoria/verificação paga**, pois apps não verificados continuam funcionando com o limite gratuito de até **100 usuários**:

1. Acesse a página **Audience** do seu projeto no Google Cloud: https://console.developers.google.com/auth/audience
2. Em **Publishing status**, clique em **Publish App** e confirme a mudança de **Testing** para **In Production** *(não é necessário submeter o app para verificação, pois ele é apenas para uso pessoal)*.
3. No Telegram, envie `/auth` **uma última vez** e conclua o login:
   - Como o app não passou por verificação pública, o Google exibirá a tela *"O Google não verificou este app"*.
   - Toque em **Avançado (Advanced) → Acessar \<nome do seu app\> (não seguro)** e conceda as permissões normalmente.
4. A partir daí, o novo `refresh_token` emitido em modo **In Production** **não expira em 7 dias** — ele permanece válido de forma contínua enquanto o bot estiver em uso (expira apenas após ~6 meses de inatividade ou se você revogar o acesso manualmente na sua Conta Google).

