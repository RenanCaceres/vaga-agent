from pathlib import Path

from vaga_agent.config import load_settings
from vaga_agent.matcher import (
    JobMatcher,
    extract_external_apply_urls,
    extract_recruiter_emails,
    extract_requested_subject,
)
from vaga_agent.models import ApplyChannel, ContractType, JobPosting, JobStatus, WorkMode


ROOT = Path(__file__).resolve().parents[1]


def _make_settings(tmp_path: Path):
    s = load_settings(ROOT)
    s.llm_provider = "offline"
    s.data_dir = tmp_path / "data"
    s.resumes_dir = tmp_path / "resumes"
    s.ensure_directories()
    return s


def test_extract_recruiter_email_and_subject():
    text = (
        "Estamos contratando Estagiário Back-end Node.js! "
        "Envie seu currículo para talentos@empresa-real.com.br com assunto: \"Estágio Node.js Remoto\". "
        "Ignore noreply@linkedin.com. Mais detalhes em https://jobs.lever.co/empresa/123"
    )
    assert extract_recruiter_emails(text) == ["talentos@empresa-real.com.br"]
    assert extract_requested_subject(text) == "Estágio Node.js Remoto"
    assert extract_external_apply_urls(text) == ["https://jobs.lever.co/empresa/123"]


def test_internship_remote_prioritized_with_1000_salary(tmp_path: Path):
    matcher = JobMatcher(_make_settings(tmp_path))
    job = JobPosting(
        external_id="li_1",
        source="linkedin_posts",
        title="Estágio em Inteligência Artificial e Automação (Python / LLMs)",
        company="StartupIA",
        location="100% Remoto",
        url="https://www.linkedin.com/posts/recrutadora_vaga-ia",
        description=(
            "Vaga de estágio remoto para estudantes de ADS ou Computação! "
            "Experiência com Python, APIs de LLMs (Gemini/OpenAI), OCR e Docker. "
            "Enviar CV para rh@startupia.com.br"
        ),
        track_hint="ai",
    )
    ev, status = matcher.evaluate(job)
    assert status == JobStatus.READY_TO_APPLY
    assert ev.eligible is True
    assert ev.track == "ai"
    assert ev.contract_type == ContractType.INTERNSHIP
    assert ev.work_mode == WorkMode.REMOTE
    assert ev.priority == 1
    assert ev.expected_salary_brl == 1000
    assert ev.recruiter_email == "rh@startupia.com.br"
    assert ev.apply_channel == ApplyChannel.EMAIL


def test_internship_hybrid_within_allowed_region_has_1200_salary(tmp_path: Path):
    matcher = JobMatcher(_make_settings(tmp_path))
    for city in ("Cornélio Procópio, PR", "Londrina, PR", "Cambé, PR"):
        job = JobPosting(
            external_id=f"gh_{city}",
            source="github:dados-br/vagas",
            title="Estágio em Análise de Dados (SQL / Power BI)",
            company="DataPR",
            location=f"Híbrido - {city}",
            url=f"https://github.com/dados-br/vagas/issues/{city}",
            description=f"Vaga de estágio híbrido em {city} para atuar com SQL, MySQL, PostgreSQL, Power BI e Excel.",
            track_hint="data",
        )
        ev, status = matcher.evaluate(job)
        assert status == JobStatus.READY_TO_APPLY, f"Hybrid in {city} should be allowed!"
        assert ev.track == "data"
        assert ev.contract_type == ContractType.INTERNSHIP
        assert ev.work_mode == WorkMode.HYBRID
        assert ev.expected_salary_brl == 1200


def test_hybrid_outside_allowed_region_is_strictly_rejected(tmp_path: Path):
    matcher = JobMatcher(_make_settings(tmp_path))
    for city in ("São Paulo, SP", "Curitiba, PR", "Maringá, PR", "Campinas, SP"):
        job = JobPosting(
            external_id=f"hyb_{city}",
            source="linkedin_posts",
            title="Estágio em Análise de Dados (SQL / Power BI)",
            company="LongeCorp",
            location=f"Híbrido - {city}",
            url=f"https://example.com/{city}",
            description=f"Vaga de estágio modelo híbrido em {city} com SQL, Python e Power BI.",
            track_hint="data",
        )
        ev, status = matcher.evaluate(job)
        assert status == JobStatus.REJECTED, f"Hybrid in {city} must be rejected!"
        assert ev.eligible is False
        assert "50 km" in ev.reason


def test_pj_junior_never_auto_applied_routed_to_manual_review(tmp_path: Path):
    matcher = JobMatcher(_make_settings(tmp_path))
    job = JobPosting(
        external_id="gh_pj",
        source="github:backend-br/vagas",
        title="[Remoto] Desenvolvedor Back-end Júnior (Node.js / PostgreSQL)",
        company="TechCorp",
        location="Remoto",
        url="https://github.com/backend-br/vagas/issues/123",
        description="Contratação PJ. Buscamos dev back-end júnior com Node.js, Express, PostgreSQL, API REST e Docker. Envie para jobs@techcorp.io",
        track_hint="backend",
    )
    ev, status = matcher.evaluate(job)
    assert ev.is_pj_only is True
    assert ev.contract_type == ContractType.PJ
    assert status == JobStatus.PJ_MANUAL_REVIEW


def test_junior_clt_approved_with_2000_salary(tmp_path: Path):
    matcher = JobMatcher(_make_settings(tmp_path))
    job = JobPosting(
        external_id="gh_clt",
        source="github:backend-br/vagas",
        title="Desenvolvedor Back-end Júnior CLT — Node.js / SQL",
        company="SoftBR",
        location="Remoto",
        url="https://github.com/backend-br/vagas/issues/456",
        description="Vaga efetiva CLT para Júnior com Node.js, TypeScript, PostgreSQL, API REST e Docker.",
        track_hint="backend",
    )
    ev, status = matcher.evaluate(job)
    assert status == JobStatus.READY_TO_APPLY
    assert ev.contract_type == ContractType.JUNIOR_CLT
    assert ev.expected_salary_brl == 2000


def test_senior_and_pleno_rejected(tmp_path: Path):
    matcher = JobMatcher(_make_settings(tmp_path))
    job = JobPosting(
        external_id="sr_1",
        source="public_apis",
        title="Desenvolvedor Back-end Sênior Node.js",
        company="MegaCorp",
        location="Remoto",
        url="https://example.com/senior",
        description="Buscamos dev sênior com 6+ anos em Node.js e PostgreSQL.",
    )
    ev, status = matcher.evaluate(job)
    assert status == JobStatus.REJECTED
    assert ev.eligible is False
