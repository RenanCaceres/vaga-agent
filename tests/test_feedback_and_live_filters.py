from pathlib import Path

from vaga_agent.config import load_settings
from vaga_agent.database import Database
from vaga_agent.email_service import EmailService
from vaga_agent.feedback_analyzer import FeedbackAnalyzer
from vaga_agent.matcher import JobMatcher
from vaga_agent.models import JobPosting, JobStatus
from vaga_agent.reporter import DailyReporter
from vaga_agent.telegram_service import TelegramService


ROOT = Path(__file__).resolve().parents[1]


def _make_settings(tmp_path: Path):
    s = load_settings(ROOT)
    s.llm_provider = "offline"
    s.dry_run = True
    s.data_dir = tmp_path / "data"
    s.resumes_dir = tmp_path / "resumes"
    s.telegram_bot_token = "fake-token"
    s.telegram_chat_id = "999888"
    s.ensure_directories()
    return s


def test_infojobs_rj_presencial_rejected_by_url_and_live_page_revalidation(tmp_path: Path):
    s = _make_settings(tmp_path)
    db = Database(tmp_path / "test.db")
    matcher = JobMatcher(s, db=db)

    # 1. URL slug `em-rio-janeiro` without Remote signal -> rejected BEFORE even launching Chromium!
    rj_job = JobPosting(
        external_id="ij_42",
        source="whatsapp:Vagas T.I.",
        title="Desenvolvedor Full Stack",
        company="WhatsApp (Vagas T.I.)",
        location="Brasil / Conforme mensagem",
        url="https://www.infojobs.com.br/vaga-de-desenvolvedor-full-stack-em-rio-janeiro__12142991.aspx",
        apply_url="https://www.infojobs.com.br/vaga-de-desenvolvedor-full-stack-em-rio-janeiro__12142991.aspx",
        description="Desenvolvedor Full Stack\nhttps://www.infojobs.com.br/vaga-de-desenvolvedor-full-stack-em-rio-janeiro__12142991.aspx",
        track_hint="fullstack",
    )
    ev, status = matcher.evaluate(rj_job)
    assert status == JobStatus.REJECTED

    # 2. Live loaded webpage showing "Rio de Janeiro - RJ" + "Presencial" -> disqualified before human alert!
    live_infojobs_text = (
        "Desenvolvedor Full Stack\n"
        "Adgraph Studio\n"
        "Rio de Janeiro - RJ\n"
        "R$ 800,00 (Bruto mensal)\n"
        "Presencial\n"
        "CANDIDATAR-ME\n"
        "Vaga de Estágio Desenvolvedor(a) Full Stack\n"
    )
    disq_st, disq_reason = matcher.check_live_page_disqualification(
        live_infojobs_text,
        "https://www.infojobs.com.br/vaga-de-desenvolvedor-full-stack-em-rio-janeiro__12142991.aspx",
        job_title="Desenvolvedor Full Stack",
    )
    assert disq_st == JobStatus.REJECTED
    assert "Presencial" in disq_reason

    # 3. Local Presencial in Londrina or Cornélio Procópio stays allowed!
    local_text = "Estágio Back-end Node.js\nEmpresa Local\nLondrina - PR\nPresencial\nCANDIDATAR-ME"
    local_st, _ = matcher.check_live_page_disqualification(local_text, "https://empresa.gupy.io/jobs/1", "Estágio Back-end")
    assert local_st is None

    # 4. Expired Indeed banner ("Essa vaga expirou no Indeed") & InHire 404 ("Opa, parece que o link que você acessou não é válido!")
    exp_st, _ = matcher.check_live_page_disqualification(
        "Essa vaga expirou no Indeed\nPossíveis motivos: a empresa não está aceitando inscrições",
        "https://br.indeed.com/viewjob?jk=9bb618e1b4af1065",
        "Desenvolvedor Fullstack Backend",
    )
    assert exp_st == JobStatus.REJECTED

    inhire_404_st, _ = matcher.check_live_page_disqualification(
        "404\nOpa, parece que o link que você acessou não é válido!\nIr para página inicial",
        "https://db1.inhire.app/vagas/880681cc/desenvolvedor-java-junior",
        "[Remoto] Dev java junior - DB1",
    )
    assert inhire_404_st == JobStatus.REJECTED

    # Passive Turnstile <script> in <head> on a 404 page is NOT a visible challenge, while an actual .cf-turnstile widget IS!
    from vaga_agent.appliers.browser_applier import detect_human_gate

    assert detect_human_gate("404 Opa", '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>') is None
    assert detect_human_gate("Checking", '<div class="cf-turnstile"></div>') is not None

    # 5. Strider #338: 5+ years of experience, C1 English, USD/International & THIS JOB IS CLOSED -> all rejected!
    strider_job = JobPosting(
        external_id="gh_strider_338",
        source="github:backend-br/vagas",
        title="[Remoto] Back-end developer Net- (Strider)",
        company="Strider",
        location="Remoto",
        url="https://github.com/backend-br/vagas/issues/12432",
        apply_url="https://app.onstrider.com/r/claudiaantunes?job=abc",
        description="VAGA INTERNACIONAL | REMOTA | USD\nUSD 4.000-6.000/mês\nInglês C1+\n5+ anos de experiência\n.NET, C#, SQL",
        track_hint="backend",
    )
    _, st_strider = matcher.evaluate(strider_job)
    assert st_strider == JobStatus.REJECTED

    live_strider_st, _ = matcher.check_live_page_disqualification(
        "Back-end Engineer\nUS Company\nSeniority 5+ years\nEnglish level C1\nRequirements: 5+ years of software development experience",
        "https://app.onstrider.com/r/claudiaantunes?job=abc",
        "Back-end Engineer",
    )
    assert live_strider_st == JobStatus.REJECTED

    # 6. Coodesh #345: GitHub label "Alocado" in Nova Lima -> rejected as distant Presencial, and deep /jobs/ URL beats bare homepage!
    from vaga_agent.matcher import extract_external_apply_urls

    urls = extract_external_apply_urls(
        "url [https://coodesh.com](https://coodesh.com/jobs/full-cycle-developer-junior-192511247) para candidatura"
    )
    assert urls[0].startswith("https://coodesh.com/jobs/full-cycle")

    coodesh_alocado = JobPosting(
        external_id="gh_coodesh_345",
        source="github:frontendbr/vagas",
        title="[Nova Lima, Brasil] Full Cycle Developer (Júnior) na Coodesh",
        company="Coodesh",
        location="Brasil",
        url="https://github.com/frontendbr/vagas/issues/8580",
        description="Labels: Júnior, CLT, Alocado\nNova Lima - MG. React, Node.js, TypeScript.",
        track_hint="fullstack",
    )
    _, st_alocado = matcher.evaluate(coodesh_alocado)
    assert st_alocado == JobStatus.REJECTED

    # 7. Title explicitly mentioning (USD) or "em dólar" -> rejected even without "5+ anos" in description!
    usd_title_only = JobPosting(
        external_id="gh_usd_only",
        source="github:backend-br/vagas",
        title="[Remoto] Back-end Engineer .Net (USD)",
        company="Strider",
        location="Remoto",
        url="https://github.com/backend-br/vagas/issues/99999",
        description="Vaga remota para desenvolvedor Node.js / .NET com pagamento em dólar.",
        track_hint="backend",
    )
    _, st_usd = matcher.evaluate(usd_title_only)
    assert st_usd == JobStatus.REJECTED

    # 8. BTG Pactual #132: live page lists "São Paulo" (with no "Remoto" mention) -> rejected before asking #Q!
    btg_st, btg_reason = matcher.check_live_page_disqualification(
        "Estágio Regular em SRE | Equipe GoldenBridge - BTG Pactual.\nTECH - INFRA\nSão Paulo\nCandidatar-se para vaga\nTemos um escritório open space.",
        "https://carreiras.btgpactual.com/vagas/tech-infra/estagio-regular/6213032004",
        "Estágio Regular em SRE",
    )
    assert btg_st == JobStatus.REJECTED
    assert "Sao Paulo" in btg_reason or "São Paulo" in btg_reason


def test_telegram_human_buttons_ok_enters_report_and_fail_triggers_self_improvement(tmp_path: Path):
    s = _make_settings(tmp_path)
    db = Database(tmp_path / "fb.db")
    tg = TelegramService(s)
    analyzer = FeedbackAnalyzer(s, db)

    # Mock outgoing Telegram HTTP calls
    sent_messages: list[str] = []
    tg.send_text_with_id = lambda text, reply_to_message_id=None, reply_markup=None: (sent_messages.append(text), len(sent_messages))[1]  # type: ignore[method-assign]
    tg._answer_callback_query = lambda cb_id, text="": None  # type: ignore[method-assign]
    tg._clear_inline_keyboard = lambda mid: None  # type: ignore[method-assign]

    j_ok, _ = db.upsert_job(
        JobPosting(external_id="ok_1", source="gupy_search", title="Estágio IA Remoto", company="TechOK", url="https://ok.gupy.io/jobs/1")
    )
    db.update_job_status(j_ok, JobStatus.WAITING_HUMAN, notes="Pausada para validação")

    j_fail, _ = db.upsert_job(
        JobPosting(
            external_id="fail_42",
            source="whatsapp:Vagas",
            title="Desenvolvedor Full Stack",
            company="Adgraph",
            url="https://www.infojobs.com.br/vaga-de-desenvolvedor-full-stack-em-rio-janeiro__12142991.aspx",
        )
    )
    db.update_job_status(j_fail, JobStatus.WAITING_HUMAN, notes="Formulário não possui botão de envio padrão identificável")

    # 1. User clicks "✅ Deu certo (Aplicada)" -> marks APLICADA_PORTAL and enters daily report!
    tg._handle_callback_query(
        {"id": "cb1", "data": f"human_ok:{j_ok}", "message": {"message_id": 100, "chat": {"id": 999888}}},
        "999888",
        db,
    )
    assert db.get_job(j_ok)["status"] == JobStatus.APPLIED_BROWSER.value

    # 2. User clicks "❌ Não deu certo" -> bot prompts for justification
    tg._handle_callback_query(
        {"id": "cb2", "data": f"human_fail:{j_fail}", "message": {"message_id": 101, "chat": {"id": 999888}}},
        "999888",
        db,
    )
    awaiting = db.list_awaiting_feedback()
    assert len(awaiting) == 1
    fid = awaiting[0]["id"]

    # 3. User replies with Renan's exact InfoJobs justification -> agent detects error & learns rules!
    just = "A vaga é para o RJ e presencialmente, não é aplicável para mim. Segundo, ele não identificou o botão de candidatar-me."
    tg._process_feedback_justification(fid, just, analyzer, reply_to_msg_id=202)

    assert db.get_job(j_fail)["status"] == JobStatus.REJECTED.value
    btn_rules = [r["rule_value"].lower() for r in db.list_learned_rules("apply_button_text")]
    loc_rules = [r["rule_value"].lower() for r in db.list_learned_rules("reject_location")]
    assert "candidatar-me" in btn_rules
    assert "rio de janeiro" in loc_rules
    assert any("Diagnóstico do seu feedback" in m and "Melhorias aplicadas" in m for m in sent_messages)

    # 4. Daily report includes BOTH the confirmed manual application AND the self-improvement section!
    reporter = DailyReporter(s, db, EmailService(s), tg)
    rep = reporter.build_report()
    assert rep["counts"]["applied"] == 1
    assert "Estágio IA Remoto" in rep["html"]
    assert "Melhorias e Aprendizados do Agente" in rep["html"]
    assert "candidatar-me" in rep["html"].lower()

    # 5. Non-agent external failure (e.g., closed job) is diagnosed honestly as NOT an agent error!
    j_ext, _ = db.upsert_job(JobPosting(external_id="ext_1", source="gupy_search", title="Estágio Dados", company="EmpZ", url="https://z.gupy.io/jobs/9"))
    fid_ext = db.create_human_feedback(j_ext, "FAILED_AWAITING_REASON", "Pausada")
    diag_ext = analyzer.process_justification(fid_ext, "A vaga já estava encerrada quando abri o link")
    assert diag_ext is not None
    assert diag_ext.was_agent_error is False
