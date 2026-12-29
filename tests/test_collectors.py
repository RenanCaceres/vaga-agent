from vaga_agent.appliers.browser_applier import detect_active_test_screen, detect_human_gate
from vaga_agent.collectors.github_vagas import parse_github_issue
from vaga_agent.collectors.gmail_alerts import parse_job_alert_html
from vaga_agent.collectors.gupy_search import parse_gupy_search_item
from vaga_agent.collectors.linkedin_posts import parse_linkedin_post_item
from vaga_agent.models import ApplyChannel


def test_parse_linkedin_post_identifies_email_and_link():
    p_email = parse_linkedin_post_item(
        title="Ana Souza no LinkedIn: #vaga #estagio #backend",
        snippet="Estamos com vaga de estágio back-end remoto! Envie currículo para selecao@startupx.com.br com assunto: Estágio Back-end",
        url="https://www.linkedin.com/posts/anasouza_vaga-123",
        track_hint="backend",
    )
    assert p_email.recruiter_name == "Ana Souza"
    assert p_email.recruiter_email == "selecao@startupx.com.br"
    assert p_email.requested_email_subject == "Estágio Back-end"
    assert p_email.apply_channel == ApplyChannel.EMAIL

    p_both = parse_linkedin_post_item(
        title="Carlos Lima no LinkedIn: Vaga Júnior IA",
        snippet="Inscreva-se em https://boards.greenhouse.io/ia/jobs/9 ou mande e-mail para rh@iacorp.com",
        url="https://www.linkedin.com/posts/carloslima_ia-99",
        track_hint="ai",
    )
    assert p_both.apply_channel == ApplyChannel.BOTH
    assert p_both.apply_url == "https://boards.greenhouse.io/ia/jobs/9"
    assert p_both.recruiter_email == "rh@iacorp.com"


def test_parse_gmail_linkedin_alert_html():
    html = """
    <html><body>
      <div>
        <a href="https://www.linkedin.com/comm/jobs/view/4012345678/?trackingId=abc">Estágio em Desenvolvimento Back-end</a>
        <span>Empresa Alfa · Remoto</span>
      </div>
      <div>
        <a href="https://www.linkedin.com/comm/jobs/view/4012345678/?trackingId=def">Ver vaga</a>
      </div>
    </body></html>
    """
    jobs = parse_job_alert_html("Novas vagas para Estágio Back-end", html, "jobalerts-noreply@linkedin.com")
    assert len(jobs) == 1
    assert jobs[0].source == "gmail_linkedin_alert"
    assert jobs[0].url == "https://www.linkedin.com/comm/jobs/view/4012345678/"


def test_parse_github_issue():
    issue = {
        "number": 777,
        "title": "[Remoto] Estágio Back-end Node.js @ NubiaTech",
        "html_url": "https://github.com/backend-br/vagas/issues/777",
        "labels": [{"name": "Estágio"}, {"name": "Remoto"}],
        "body": "Atuação com Node.js e PostgreSQL. Envie CV para vagas@nubiatech.com.br",
    }
    jp = parse_github_issue(issue, "backend-br/vagas", "backend")
    assert jp is not None
    assert jp.company == "NubiaTech"
    assert jp.recruiter_email == "vagas@nubiatech.com.br"
    assert jp.apply_channel == ApplyChannel.EMAIL


def test_captcha_and_human_gate_detection():
    assert detect_human_gate("Por favor confirme que você não sou um robô", "<div></div>") is not None
    assert detect_human_gate("Continue", '<iframe src="https://challenges.cloudflare.com/turnstile"></iframe>') is not None
    assert detect_human_gate("Acesse sua conta Gupy para continuar", "<div>Login</div>") is not None
    # Job descriptions listing Gupy stages must NOT falsely block clicking "Candidatar-se"
    assert detect_human_gate("Etapas da vaga: 1. Cadastro, 2. Mapeamento de perfil, 3. Fit cultural", "<div></div>") is None
    assert detect_human_gate("Formulário de Candidatura — Nome Completo", "<form><input name='name'/></form>") is None


def test_gupy_active_test_screen_stops_after_registration():
    assert detect_active_test_screen("Etapa 2: Clique em Iniciar teste para começar o teste de lógica") is not None
    assert detect_active_test_screen("Questão 1 de 15 — Tempo restante para responder") is not None
    assert detect_active_test_screen("Etapas do processo: Cadastro, Fit cultural, Entrevista") is None


def test_parse_gupy_search_item():
    jp = parse_gupy_search_item(
        title="Estágio em Desenvolvimento Back-end - Gupy",
        snippet="Vaga de estágio remoto em Node.js e SQL.",
        url="https://acme-tech.gupy.io/jobs/7891234",
        track_hint="backend",
    )
    assert jp.company == "Acme Tech"
    assert jp.source == "gupy_search"
    assert jp.apply_url == "https://acme-tech.gupy.io/jobs/7891234"
