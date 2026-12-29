# Guia de Cadastro — Como preparar suas APIs para o Vaga-Agent 24/7

Este guia lista **tudo o que você precisa cadastrar** para o seu agente de vagas rodar 24h/7d no servidor.  
Todas as contas abaixo são **100% gratuitas e NÃO pedem cartão de crédito**!

---

## O que você NÃO precisa criar (já será compartilhado com você)
- **Servidor 24/7 (Docker):** já ficará rodando para você.
- **Bot do Telegram:** você vai usar o **mesmo bot** já criado (só precisa clicar em `/start` e pegar seu número de Chat ID — passo 6 abaixo).
- **WhatsApp de grupos de vagas:** vai aproveitar o mesmo monitoramento de grupos já conectado.

---

## O que você PRECISA criar (suas contas próprias)

> **Por que cada conta abaixo precisa ser sua?**  
> - O **Gmail** precisa ser o seu porque os currículos saem do seu e-mail para os recrutadores (e as respostas voltam para você).  
> - As **APIs de IA e busca** precisam ser suas para você ter sua própria cota gratuita mensal inteira, sem dividir nem esgotar os créditos com outra pessoa.

### 1. Gmail + Senha de App Oficial *(Obrigatório)*
Usado para enviar candidaturas com seu currículo PDF, ler alertas do LinkedIn, te enviar perguntas novas de formulários e mandar seu relatório diário.

1. Ative a **Verificação em 2 Etapas** na sua Conta Google (caso ainda não esteja ativa):  
   🔗 [https://myaccount.google.com/security](https://myaccount.google.com/security)
2. Crie uma **Senha de App** específica para o agente:  
   🔗 [https://myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords)
   - Nome sugerido: `Vaga Agent`
   - Clique em **Criar** e anote a senha de 16 letras que aparecer na tela (ex.: `abcd efgh ijkl mnop`).
3. Ative o **IMAP** no seu Gmail (para o agente ler alertas de vagas e suas respostas):
   - Abra [https://mail.google.com](https://mail.google.com) → clique na engrenagem **⚙ (Ver todas as configurações)** → aba **Encaminhamento e POP/IMAP** → marque **Ativar IMAP** → clique em **Salvar alterações**.

📌 **Envie para quem vai hospedar:** `EMAIL_ADDRESS` (seu Gmail) + `EMAIL_APP_PASSWORD` (as 16 letras).

---

### 2. Google Gemini API — Inteligência Artificial *(Obrigatório · Grátis)*
É o "cérebro" que avalia cada vaga e adapta seu currículo PDF para os requisitos daquela vaga.

1. Acesse o Google AI Studio com sua conta Google:  
   🔗 [https://aistudio.google.com/apikey](https://aistudio.google.com/apikey)
2. Aceite os termos e clique em **Create API Key** (*Criar chave de API*).
3. Copie a chave gerada.

📌 **Envie:** `GEMINI_API_KEY`.

---

### 3. APIs de Busca de Vagas (Posts do LinkedIn + Gupy) — Failover Gratuito *(Obrigatório · Sem cartão)*
O agente usa uma **cascata automática** (Plano A → Plano B → Plano C). Quando os créditos do Plano A acabarem ou falharem, ele troca sozinho para o próximo — mantendo tudo **grátis todos os meses**!

#### Plano A — Serper.dev *(2.500 buscas grátis iniciais · sem cartão)*
1. Acesse 🔗 [https://serper.dev](https://serper.dev) e clique em **Sign Up** (pode entrar com o Google).
2. No menu lateral esquerdo, clique em **API Key** e copie sua chave.
- 📌 **Envie:** `SERPER_API_KEY`.

#### Plano B — Tavily *(1.000 buscas grátis TODO MÊS · renova dia 1º · sem cartão)*
1. Acesse 🔗 [https://app.tavily.com](https://app.tavily.com) e crie conta grátis (Google ou GitHub).
2. Na tela inicial (**Overview**), copie sua chave (começa com `tvly-...`).
- 📌 **Envie:** `TAVILY_API_KEY`.

#### Plano C — SerpApi *(250 buscas Google grátis TODO MÊS · sem cartão)*
1. Acesse 🔗 [https://serpapi.com/users/sign_up](https://serpapi.com/users/sign_up) e crie uma conta no plano **Free**.
2. Confirme e-mail/telefone (se pedido) e copie sua chave em:  
   🔗 [https://serpapi.com/manage-api-key](https://serpapi.com/manage-api-key)
- 📌 **Envie:** `SERPAPI_API_KEY`.

---

### 4. Jooble BR *(Opcional · Recomendado · Grátis)*
Traz vagas extras do Brasil diretamente por API.
1. Acesse 🔗 [https://br.jooble.org/api/about](https://br.jooble.org/api/about).
2. Preencha o formulário rápido (nome, seu Gmail e pode colocar o link do seu LinkedIn no campo de site).
3. A Jooble enviará a chave no seu e-mail.
- 📌 **Envie:** `JOOBLE_API_KEY`.

---

### 5. GitHub Token *(Opcional — só se sua área for Tecnologia / Programação / Dados)*
Permite ler repositórios abertos de vagas tech (`backend-br/vagas`, `dados-br/vagas`, etc.) sem limite de acessos.
1. Acesse 🔗 [https://github.com/settings/personal-access-tokens/new](https://github.com/settings/personal-access-tokens/new).
2. Nome: `vaga-agent-read` · Expiração: `1 year` · **Repository access:** deixe em **Public Repositories (read-only)** (não marque mais nada).
3. Clique em **Generate token** e copie (`github_pat_...`).
- 📌 **Envie:** `GITHUB_TOKEN`.

---

### 6. Telegram — Usando o Mesmo Bot *(Leva 15 segundos!)*
Você **não** precisa criar um bot novo! Basta liberar o bot já existente para te mandar mensagens privadas:
1. Abra o link do bot no seu Telegram (peça o `@` do bot para quem está hospedando) e aperte **Iniciar (`/start`)**.
2. Depois abra conversa com **`@userinfobot`** no Telegram e envie `/start`.
3. Copie o número que aparecer em **`Id`** (exemplo: `123456789`).
- 📌 **Envie:** `TELEGRAM_CHAT_ID`.

---

### 7. Alertas Oficiais no LinkedIn + Conta na Gupy *(Recomendado)*
1. **No LinkedIn (risco zero de bloqueio):** faça 2 ou 3 buscas com os cargos que você deseja (ex.: sua área + Brasil/Remoto + sua cidade) e ative o botão **"Criar alerta de vaga"** escolhendo **Diariamente por e-mail** para o mesmo Gmail do passo 1. O agente vai ler esses alertas sozinho!
2. **Na Gupy:** deixe seu perfil atualizado em [https://portal.gupy.io](https://portal.gupy.io) (se quiser que o agente registre candidaturas na Gupy para você, depois faremos 1 login rápido pelo acesso remoto do servidor).

---

## Checklist final — o que enviar para configurar seu agente
- [ ] **Currículo atual** (PDF ou texto) + links (LinkedIn, portfólio/GitHub se tiver)
- [ ] **Preferências de vaga:** cargos/área desejada, nível (Estágio / Júnior / Pleno), aceita PJ ou só CLT, pretensão salarial, cidades aceitas para híbrido/presencial, aceita remoto/mudança, formação/período e previsão de formatura
- [ ] `EMAIL_ADDRESS` + `EMAIL_APP_PASSWORD` (Gmail com IMAP ativado)
- [ ] `GEMINI_API_KEY`
- [ ] `SERPER_API_KEY` (Plano A)
- [ ] `TAVILY_API_KEY` (Plano B)
- [ ] `SERPAPI_API_KEY` (Plano C)
- [ ] `TELEGRAM_CHAT_ID` (depois de dar `/start` no bot!)
- [ ] *(Opcional)* `JOOBLE_API_KEY` e `GITHUB_TOKEN`
