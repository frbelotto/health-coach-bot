# Mini Health Coach (`health-coach-bot`)

Assistente pessoal privado no **Telegram** integrado à **Google Health API v4** e construído com **Pydantic AI** (agnóstico de provedor de LLM), pensado para substituir o Health Coach nativo quando não há um dispositivo Fitbit conectado.

## Recursos

- **Registro por foto, áudio ou texto:** envie uma foto da refeição no Telegram para estimar calorias, macronutrientes e hidratação.
- **Confirmação e refinamento conversacional:** prévia obrigatória com botões **Salvar no Google Health**, **Alternar (Separar / Agrupar)** e **Cancelar**, além de ajustes por texto/áudio (porções, ingredientes, data/hora e tipo de refeição).
- **Desfazer pós-envio:** botão inline que remove os registros via `:batchDelete`.
- **Coach completo:** consulta dados reais de alimentação, hidratação, exercícios, passos e sono via Google Health API v4, com perfil opcional (`/perfil`) e memória curta no SQLite.
- **Economia de cota (Free Tier):** fallback automático de modelos (`FallbackModel` do Pydantic AI), redimensionamento de fotos e comandos determinísticos (`/hoje`, `/agua 500`) sem consumo de IA.
- **Proatividade:** alerta no 6º dia antes da expiração de 7 dias do OAuth em modo *Testing* e resumo semanal automático.
- **Segurança:** acesso restrito a `ALLOWED_TELEGRAM_USER_ID`, Telegram via *long polling* e callback OAuth ouvindo apenas em `127.0.0.1:8080` (Tailscale Serve / túnel SSH).

## Início rápido

```bash
cp .env.example .env
# Preencha as chaves no .env
docker compose up -d --build
```

Veja o passo a passo completo em [docs/SETUP_GUIDE.md](docs/SETUP_GUIDE.md).
