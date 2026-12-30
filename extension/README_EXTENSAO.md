# Extensão de Navegador — Vaga-Agent Copilot (Opera GX / Chrome / Edge / Brave)

Extensão Manifest V3 que se conecta ao seu servidor local do **Vaga-Agent** (`vaga-agent-24x7`) para:

1. **Analisar a vaga ANTES de preencher:** ao abrir uma vaga no LinkedIn, InHire, Gupy, Greenhouse, Lever, Ashby, etc., valida elegibilidade contra suas regras (Brasil, 50 km / Londrina / Cambé, Estágio/Júnior CLT, sem PJ automático, sem Sênior/Pleno).
   - Se a vaga **não fizer sentido**, exibe um alerta resumido perguntando **"Tem certeza?"** antes de preencher qualquer coisa.
2. **Preencher portais no seu próprio navegador (sem burlar CAPTCHA/Turnstile!):** gera um **currículo PDF sob medida (1 página)** no servidor, anexa automaticamente no campo de currículo e preenche seus dados (Nome, CPF, E-mail, Celular, LinkedIn, País → Cidade em cascata, Pretensão, etc.).
3. **Capturar vagas da Gupy e e-mails em 2º plano:** ao abrir uma vaga compatível da Gupy (ou clicar nela pelo LinkedIn), a extensão avisa na hora que já capturou e o agente preenche em segundo plano no servidor (com avisos e `#Q` no Telegram).

---

## Como instalar no Opera GX / Google Chrome (2 minutos)

1. Copie a pasta `extension/` deste repositório para o seu computador (ou clone o repositório no Windows).
2. Abra `opera://extensions` (no **Opera GX**) ou `chrome://extensions` (no **Chrome**).
3. Ative o botão **Modo do desenvolvedor** (canto superior direito).
4. Clique em **Carregar sem compactação** (*Load unpacked*) e selecione a pasta `extension/`.
5. Clique no ícone do **Vaga-Agent Copilot** na barra do navegador:
   - **Servidor Vaga-Agent (URL):** `http://IP_DO_SEU_SERVIDOR:8765` (ex.: `http://192.168.1.8:8765` na rede local ou `http://127.0.0.1:8765` no mesmo PC).
   - **Chave da Extensão:** cole a mesma `EXTENSION_API_KEY` configurada no `.env` do servidor.
   - Clique em **💾 Salvar** e verifique o selo verde **Conectado**!

---

## Segurança e privacidade

- Nenhum dado pessoal (CPF, e-mail, currículo) fica salvo dentro do código da extensão — tudo vem dinamicamente do seu servidor local autenticado pela `EXTENSION_API_KEY`.
- No LinkedIn, a extensão opera em modo **100% passivo** (lê apenas a vaga que você mesmo abriu, sem scraping automático e sem cliques automatizados no LinkedIn).
- Em portais com CAPTCHA/Cloudflare Turnstile (como InHire), você conclui o envio normalmente no seu próprio navegador humano.
