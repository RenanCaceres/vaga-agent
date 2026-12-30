from pathlib import Path

from vaga_agent.collectors.whatsapp_groups import looks_like_whatsapp_job, parse_whatsapp_job_message
from vaga_agent.config import load_settings
from vaga_agent.matcher import JobMatcher
from vaga_agent.models import ApplyChannel, JobPosting, JobStatus


ROOT = Path(__file__).resolve().parents[1]


def _make_settings(tmp_path: Path):
    s = load_settings(ROOT)
    s.llm_provider = "offline"
    s.data_dir = tmp_path / "data"
    s.resumes_dir = tmp_path / "resumes"
    s.ensure_directories()
    return s


def test_brazil_only_rejects_international_english_jobs(tmp_path: Path):
    matcher = JobMatcher(_make_settings(tmp_path))

    intl_jobs = [
        JobPosting(
            external_id="intl_1",
            source="linkedin_posts",
            title="WE ARE HIRING: DATA ANALYST INTERNS (PAID)",
            company="Analytics Career Connection",
            location="Remote - United States",
            url="https://www.linkedin.com/posts/intl-1",
            description="Paid remote Data Analyst internship in the USA! SQL, Python, Power BI. Apply at jobs@uscorp.com",
            track_hint="data",
        ),
        JobPosting(
            external_id="intl_2",
            source="linkedin_posts",
            title="Junior Backend Developer (Node.js / Python)",
            company="EuroTech",
            location="Remote - Europe (EU only)",
            url="https://www.linkedin.com/posts/intl-2",
            description="Looking for a junior Node.js and PostgreSQL developer based in Germany or EU.",
            track_hint="backend",
        ),
        JobPosting(
            external_id="intl_3",
            source="linkedin_posts",
            title="5 Fresh Graduate Jobs & Remote Tech Internships",
            company="Jansoft Global",
            location="Remote",
            url="https://www.linkedin.com/posts/intl-3",
            description="Hiring fresh graduates for Python and SQL remote roles. Send CV to hr@global.io",
            track_hint="backend",
        ),
    ]

    for jp in intl_jobs:
        ev, status = matcher.evaluate(jp)
        assert status == JobStatus.REJECTED, f"International job '{jp.title}' must be rejected!"
        assert "Brasil" in ev.reason


def test_brazil_only_keeps_portuguese_and_brazil_jobs(tmp_path: Path):
    matcher = JobMatcher(_make_settings(tmp_path))
    br_job = JobPosting(
        external_id="br_1",
        source="linkedin_posts",
        title="Estágio Back-end Node.js / Python (100% Remoto)",
        company="StartupBR",
        location="Remoto - Brasil",
        url="https://www.linkedin.com/posts/br-1",
        description="Vaga de estágio remoto no Brasil para atuar com Node.js, Python, PostgreSQL e Docker. Envie currículo para talentos@startupbr.com.br",
        track_hint="backend",
    )
    ev, status = matcher.evaluate(br_job)
    assert status == JobStatus.READY_TO_APPLY
    assert ev.eligible is True


def test_whatsapp_forum_distinguishes_chat_from_real_job():
    # Casual chat & questions -> ignored
    ok, _ = looks_like_whatsapp_job("Bom dia pessoal! Tudo bem por aí?", mode="forum")
    assert ok is False

    ok, _ = looks_like_whatsapp_job("Pessoal, alguém sabe se vale a pena estudar PostgreSQL ou MySQL primeiro para estágio?", mode="forum")
    assert ok is False

    # Job seeker asking for a job -> ignored!
    ok, _ = looks_like_whatsapp_job(
        "Olá pessoal, estou procurando estágio em Back-end Node.js ou Dados SQL, segue meu currículo no LinkedIn!",
        mode="forum",
    )
    assert ok is False

    # Actual job announcement posted inside a forum group -> ACCEPTED & parsed!
    real_post = (
        "🔥 Galera, abriu vaga de Estágio em Análise de Dados e IA aqui no meu time!\n"
        "Modelo: 100% Remoto (Brasil)\n"
        "Requisitos: SQL, Python, Power BI (diferencial: LLMs / automação)\n"
        "Bolsa-auxílio: R$ 1.500 + benefícios.\n"
        "Interessados enviar currículo para rh@dadosbrasil.com.br com assunto: Estágio Dados & IA"
    )
    jp = parse_whatsapp_job_message("Comunidade Dev PR", real_post, mode="forum", track_hint="data")
    assert jp is not None
    assert jp.source == "whatsapp:Comunidade Dev PR"
    assert jp.recruiter_email == "rh@dadosbrasil.com.br"
    assert jp.requested_email_subject == "Estágio Dados & IA"
    assert jp.apply_channel == ApplyChannel.EMAIL


def test_whatsapp_jobs_only_extracts_gupy_link():
    msg = (
        "Vaga de Estágio em Desenvolvimento Back-end (Node.js / PostgreSQL) — 100% Remoto!\n"
        "Inscreva-se pela Gupy: https://techbr.gupy.io/jobs/9988776"
    )
    jp = parse_whatsapp_job_message("Vagas TI Brasil", msg, mode="jobs_only", track_hint="backend")
    assert jp is not None
    assert jp.apply_url == "https://techbr.gupy.io/jobs/9988776"
    assert jp.apply_channel == ApplyChannel.EXTERNAL_LINK


def test_waha_group_matching_by_name_and_chat_id():
    from vaga_agent.collectors.whatsapp_groups import _extract_channel_invite_code, match_waha_group

    waha_groups = [
        {"id": "1203630001@g.us", "name": "🚀 Vagas de TI — Brasil", "kind": "group"},
        {"id": "1203630002@g.us", "name": "Comunidade Dev PR (Fórum)", "kind": "group"},
        {"id": "1203639999@newsletter", "name": "Canal Vagas Tech BR", "kind": "channel"},
    ]
    m1 = match_waha_group({"name": "Vagas de TI"}, waha_groups)
    assert m1 is not None and m1["id"] == "1203630001@g.us"

    m2 = match_waha_group({"chat_id": "1203630002@g.us", "name": "Qualquer"}, waha_groups)
    assert m2 is not None and m2["id"] == "1203630002@g.us"

    m3 = match_waha_group({"name": "Canal Vagas Tech BR"}, waha_groups)
    assert m3 is not None and m3["id"] == "1203639999@newsletter"

    m4 = match_waha_group({"name": "Meu Canal", "invite_url": "https://whatsapp.com/channel/0029VaAbCdEf123"}, waha_groups)
    assert m4 is not None and _extract_channel_invite_code(m4["invite_url"]) == "0029VaAbCdEf123"


def test_whatsapp_strips_affiliate_footer_and_rejects_promo_links():
    from vaga_agent.collectors.whatsapp_groups import parse_whatsapp_job_messages

    # Pure hardware/WhatsApp-group promo -> must be discarded!
    promo_msg = "🚨 *Para de pagar caro em peça de PC!* Entre no grupo: https://chat.whatsapp.com/Fp0qOZeHJIlEhMmLoZqbrD"
    assert parse_whatsapp_job_messages("Vagas Tech", promo_msg, mode="jobs_only") == []

    # Course promo with Hotmart affiliate link -> must be discarded!
    course_msg = (
        "*🚨APRENDA PROGRAMAR DO ZERO*\n"
        "*⚠️ PROMOÇÃO EXCLUSIVA POR TEMPO LIMITADO!*\n"
        "*💥 90% OFF* De R$100 por apenas R$9\n"
        "👉 https://go.hotmart.com/H102932045H"
    )
    assert parse_whatsapp_job_messages("Comuna", course_msg, mode="jobs_only") == []

    # Real job post with an appended Hotmart affiliate footer -> keeps job & real link, drops Hotmart!
    mixed_msg = (
        "*📍Engenheiro(a) de Software Júnior (Python/Node.js e IA)* @all\n"
        "Modelo: 100% Remoto | CLT\n"
        "Inscreva-se: https://empresa.gupy.io/jobs/123456\n"
        "______________\n"
        "*🚨APRENDA PROGRAMAR DO ZERO* 90% OFF\n"
        "👉 https://go.hotmart.com/Y95332081F"
    )
    items = parse_whatsapp_job_messages("Vagas Tech", mixed_msg, mode="jobs_only")
    assert len(items) == 1
    assert items[0].apply_url == "https://empresa.gupy.io/jobs/123456"
    assert "hotmart" not in items[0].description.lower()
    assert items[0].title == "Engenheiro(a) de Software Júnior (Python/Node.js e IA)"


def test_whatsapp_splits_multi_job_digest_and_ignores_discord_invite():
    from vaga_agent.collectors.whatsapp_groups import parse_whatsapp_job_messages

    digest = (
        "Segue as vagas de hoje\n\n"
        "Postamos muito mais vagas de T.I. DIARIAMENTE em nosso Discord: https://discord.gg/kHcNNKbJyw\n\n"
        "ESTAGIO | FRONT END E FULL STACK\n"
        "https://trilhadev.com.br/vaga/estagio-front-end-e-full-stack-agx-software\n\n"
        "Desenvolvedor(a) Backend Javascript (Node.js) Jr\n"
        "https://trilhadev.com.br/vaga/desenvolvedor-a-backend-javascript-node-js-jr-omni\n\n"
        "Staff Software Engineer\n"
        "https://br.linkedin.com/jobs/view/staff-software-engineer-4498726774"
    )
    items = parse_whatsapp_job_messages("Vagas T.I.", digest, mode="jobs_only")
    assert len(items) == 3
    assert all("discord.gg" not in j.apply_url for j in items)
    assert items[0].title == "ESTAGIO | FRONT END E FULL STACK"
    assert items[0].apply_url.startswith("https://trilhadev.com.br/vaga/estagio")
    assert items[1].title == "Desenvolvedor(a) Backend Javascript (Node.js) Jr"
    assert items[2].title == "Staff Software Engineer"


def test_matcher_blocks_india_even_with_synthetic_location_and_blocks_non_tech_and_exclusive_pcd(tmp_path: Path):
    from vaga_agent.appliers.browser_applier import detect_human_gate
    from vaga_agent.browser_lock import is_manual_control_active, set_manual_control

    matcher = JobMatcher(_make_settings(tmp_path))

    # Foreign India job with synthetic default location "Brasil / Remoto" -> MUST BE REJECTED!
    india_job = JobPosting(
        external_id="in_1",
        source="linkedin_posts",
        title="#hiring #backend #python #node #mumbai #immediatejoiner",
        company="Recrutador LinkedIn",
        location="Brasil / Remoto",
        url="https://www.linkedin.com/posts/india-1",
        recruiter_email="somya@buzzhire.in",
        description="Hiring for a Backend software engineer role with a Mumbai based SaaS startup. Python, Node.",
        track_hint="backend",
    )
    ev_in, st_in = matcher.evaluate(india_job)
    assert st_in == JobStatus.REJECTED

    # Exclusive affirmative PCD job -> rejected (non-PCD profile), while inclusive "PcDs são sempre bem-vindas" stays allowed!
    pcd_excl = JobPosting(
        external_id="pcd_1",
        source="jooble_br",
        title="Estágio em Dados [Vaga Afirmativa PCD]",
        company="EmpresaX",
        location="Brasil",
        url="https://exemplo.com.br/vaga/pcd",
        description="Vaga afirmativa exclusiva para PCD em análise de dados e SQL.",
        track_hint="data",
    )
    _, st_pcd = matcher.evaluate(pcd_excl)
    assert st_pcd == JobStatus.REJECTED

    pcd_incl = JobPosting(
        external_id="pcd_2",
        source="gupy_search",
        title="Estágio em Análise de Dados e IA",
        company="InstitutoTech",
        location="Remoto - Brasil",
        url="https://instituto.gupy.io/jobs/123",
        description="PcDs são sempre bem-vindas. Estágio 100% remoto em Análise de Dados, SQL, Python e IA.",
        track_hint="data",
    )
    _, st_incl = matcher.evaluate(pcd_incl)
    assert st_incl == JobStatus.READY_TO_APPLY

    # Non-tech title -> rejected even if description mentions "Excel" / "dados"
    sales_job = JobPosting(
        external_id="sales_1",
        source="jooble_br",
        title="Estágio em Vendas Regionais | Curitiba - Paraná",
        company="EmpresaY",
        location="Brasil",
        url="https://br.jooble.org/jdp/123",
        description="Atuar na área de vendas utilizando Excel para analisar dados comerciais.",
        track_hint="data",
    )
    _, st_sales = matcher.evaluate(sales_job)
    assert st_sales == JobStatus.REJECTED

    # Passive recaptcha script in <head> is NOT a visible challenge, while actual Turnstile/reCAPTCHA widgets ARE paused!
    assert detect_human_gate("Estágio Dev Front End", '<script src="https://www.google.com/recaptcha/api.js"></script>') is None
    assert detect_human_gate("Verifique se você é humano", "<div>challenge</div>") is not None
    assert detect_human_gate("Loading", '<div class="cf-turnstile"></div>') is not None

    # Manual noVNC pause lock works cleanly
    assert is_manual_control_active(tmp_path) is False
    set_manual_control(tmp_path, True, "test")
    assert is_manual_control_active(tmp_path) is True
    set_manual_control(tmp_path, False)
    assert is_manual_control_active(tmp_path) is False
