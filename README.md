# Vaga-Agent 24/7 — Agente Autônomo de Busca de Vagas & Currículo ATS

Sistema em **Python + Docker + Chromium/noVNC** projetado para rodar **24h/7d** (Home Server ou VPS), com suporte a **múltiplas instâncias/usuários** (cada pessoa usa seu próprio `.env`, `master_profile.yaml` e `qa_bank.yaml`):

1. **Coleta 24/7 (Somente Brasil):** monitora posts públicos de recrutadores no LinkedIn (via cascata de APIs de busca **sem risco de ban** na conta do LinkedIn), vagas da **Gupy**, alertas oficiais de vagas no **Gmail IMAP**, **grupos do WhatsApp Web** (modo `jobs_only` e modo `forum` com filtro por IA, 100% somente leitura), **GitHub Vagas** e **Jooble BR**.
2. **Failover Automático de Busca:** cascata `Serper (Plano A) → Tavily (Plano B) → SerpApi (Plano C)` com circuit breaker automático.
3. **Triagem Inteligente + Guardrails Rígidos:** prioriza Estágio e Júnior CLT, separa vagas **PJ** para análise manual (nunca aplica sozinho), bloqueia vagas internacionais e aplica filtro regional para vagas Híbridas.
4. **Personalização de Currículo ATS (1 página PDF):** gera um currículo PDF personalizado por vaga usando **apenas fatos reais** do `config/master_profile.yaml`.
5. **Q&A com Memória por E-mail:** responde formulários usando `config/qa_bank.yaml` + tabela `qa_learned`. Se surgir uma pergunta nova, pausa a vaga, envia `[VAGA-AGENT #Q<id>]` por e-mail, memoriza sua resposta e retoma automaticamente.
6. **Gupy (Registro Seguro) & Respeito a CAPTCHAs:** registra candidaturas na Gupy com sua sessão no Chromium/noVNC e **para antes de qualquer teste** (você recebe o e-mail oficial da Gupy para fazer os testes). Nunca burla CAPTCHA/Cloudflare/2FA.
7. **Relatório Diário (E-mail HTML + Telegram):** resumo diário com links das vagas aplicadas, PDFs gerados, vagas PJ separadas e pendências.

> **Vai hospedar o agente para outra pessoa (compartilhando o mesmo servidor, bot do Telegram e WhatsApp)?**  
> Envie para ela o guia pronto passo a passo: **[GUIA_NOVA_USUARIA.md](./GUIA_NOVA_USUARIA.md)**!

---

## Como configurar do zero (Self-Hosting com Docker)

### 1. Copie os arquivos de exemplo
```bash
cp .env.example .env
cp config/master_profile.example.yaml config/master_profile.yaml
cp config/qa_bank.example.yaml config/qa_bank.yaml
cp config/whatsapp_groups.example.yaml config/whatsapp_groups.yaml
```

### 2. Preencha seus dados e APIs gratuitas
- **`config/master_profile.yaml`**: suas experiências, projetos, habilidades e formação.
- **`config/qa_bank.yaml`**: respostas frequentes, pretensão salarial, cidades permitidas no híbrido e regras (PJ, somente Brasil).
- **`.env`**:
  - **`GEMINI_API_KEY`**: [Google AI Studio](https://aistudio.google.com/apikey) (grátis, usa `gemini-flash-lite-latest` com fallback automático).
  - **`EMAIL_ADDRESS`** e **`EMAIL_APP_PASSWORD`**: seu Gmail + [Senha de App oficial](https://myaccount.google.com/apppasswords) (com IMAP ativado no Gmail).
  - **Failover de busca (sem cartão):**
    - Plano A (`SERPER_API_KEY`): [serper.dev](https://serper.dev) — 2.500 buscas grátis iniciais.
    - Plano B (`TAVILY_API_KEY`): [app.tavily.com](https://app.tavily.com) — 1.000 buscas grátis/mês.
    - Plano C (`SERPAPI_API_KEY`): [serpapi.com/users/sign_up](https://serpapi.com/users/sign_up) — 250 buscas Google grátis/mês.
  - **Opcionais gratuitos:** `GITHUB_TOKEN` (somente leitura pública), `JOOBLE_API_KEY` ([br.jooble.org/api/about](https://br.jooble.org/api/about)) e Telegram (`TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`).

### 3. Teste em modo seguro (`DRY_RUN=true`)
```bash
docker compose up -d --build
docker compose logs -f
```
Em `DRY_RUN=true`, o agente coleta vagas, gera PDFs em `generated_resumes/` e envia o relatório de teste sem disparar candidaturas reais.

### 4. Login único na Gupy e WhatsApp (via WAHA existente ou noVNC)
- **Se você já tem um container WAHA rodando (recomendado — zero RAM extra e zero QR Code novo!):**
  1. Preencha `WAHA_BASE_URL=http://beautyflow-waha:3000`, `WAHA_API_KEY` e `WAHA_SESSION=default` no `.env`.
  2. Suba conectado à rede do WAHA com o overlay [docker-compose.waha.yml](./docker-compose.waha.yml):
     ```bash
     docker compose -f docker-compose.yml -f docker-compose.waha.yml up -d
     ```
  3. Liste os nomes exatos e IDs (`@g.us`) dos seus grupos e coloque em `config/whatsapp_groups.yaml`:
     ```bash
     docker compose exec vaga-agent vaga-agent waha-groups
     ```
- **Para a Gupy (ou WhatsApp Web sem WAHA):**
  ```bash
  docker compose exec -it vaga-agent vaga-agent browser-login --url https://portal.gupy.io
  ```
  Acesse `http://localhost:6080/vnc.html` (localmente ou via túnel SSH `ssh -L 6080:127.0.0.1:6080 usuario@servidor`), faça login e pressione **ENTER** no terminal.

### 5. Ative produção no `.env`
```env
DRY_RUN=false
AUTO_SEND_EMAIL=true
AUTO_APPLY_BROWSER=true
```
```bash
docker compose up -d
```

---

## Hospedando uma 2ª instância (para uma amiga no mesmo servidor)
Basta criar uma segunda pasta (ex.: `vaga-agent-amiga/`) apontando para os arquivos dela (`config/`, `.env`, `data/`, `generated_resumes/`, `browser_profile/`), trocar a porta do noVNC no `docker-compose.yml` dela (ex.: `127.0.0.1:6081:6080` e `container_name: vaga-agent-amiga`) e colocar:
- O **mesmo `TELEGRAM_BOT_TOKEN`** que você já usa, porém com o **`TELEGRAM_CHAT_ID` dela** (assim o mesmo bot envia os alertas dela só no Telegram dela!).
- As **APIs próprias dela** (Gmail + Senha de App, Gemini, Serper, Tavily, SerpApi) para que ela tenha cota gratuita independente e os e-mails saiam da conta dela.

---

## Comandos CLI úteis
```bash
docker compose exec vaga-agent vaga-agent tailor-samples
docker compose exec vaga-agent vaga-agent run-once
docker compose exec vaga-agent vaga-agent poll-replies
docker compose exec vaga-agent vaga-agent send-report
docker compose exec vaga-agent vaga-agent status
```
