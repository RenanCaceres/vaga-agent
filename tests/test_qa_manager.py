from pathlib import Path

from vaga_agent.config import load_settings
from vaga_agent.database import Database
from vaga_agent.models import ContractType, JobPosting, JobStatus, WorkMode
from vaga_agent.qa_manager import QAManager, extract_clean_email_reply, extract_question_id


ROOT = Path(__file__).resolve().parents[1]


def test_qa_known_and_salary_context(tmp_path: Path):
    s = load_settings(ROOT)
    s.llm_provider = "offline"
    db = Database(tmp_path / "test.db")
    qa = QAManager(s, db)

    assert "30/06/2028" in (qa.lookup_answer("Qual sua previsão de formatura?") or "")
    assert "5º período" in (qa.lookup_answer("Em qual período da faculdade você está?") or "")
    assert "CNH" in (qa.lookup_answer("Você possui CNH?") or "")
    assert qa.lookup_answer("Qual sua orientação sexual (diversidade)?") is not None

    # Context-aware salary expectations
    assert qa.lookup_answer("Qual sua pretensão salarial?", ContractType.INTERNSHIP, WorkMode.REMOTE) == "R$ 1.000,00"
    assert qa.lookup_answer("Qual sua bolsa auxílio desejada?", ContractType.INTERNSHIP, WorkMode.HYBRID) == "R$ 1.200,00"
    assert qa.lookup_answer("Qual sua pretensão salarial?", ContractType.JUNIOR_CLT, WorkMode.REMOTE) == "R$ 2.000,00"


def test_unknown_question_pause_email_reply_and_memorization(tmp_path: Path):
    s = load_settings(ROOT)
    s.llm_provider = "offline"
    db = Database(tmp_path / "test.db")
    qa = QAManager(s, db)

    job_id, _ = db.upsert_job(
        JobPosting(
            external_id="form_1",
            source="public_apis",
            title="Estágio IA",
            company="AcmeAI",
            url="https://boards.greenhouse.io/acme/jobs/1",
        )
    )
    brand_new_q = "Você já trabalhou com Kubernetes em ambiente produtivo AWS?"
    assert qa.lookup_answer(brand_new_q) is None

    qid = qa.register_unknown_question(job_id, brand_new_q, field_selector="input_k8s")
    assert db.get_job(job_id)["status"] == JobStatus.WAITING_QA.value

    raw_reply = (
        "Ainda não em produção AWS, mas tenho experiência prática com Docker e Docker Compose em servidores Linux.\n\n"
        "Em ter., 29 de dez. de 2026 às 10:00, Vaga-Agent escreveu:\n"
        "> Olá Renan, o agente encontrou uma pergunta..."
    )
    assert extract_question_id(f"Re: [VAGA-AGENT #Q{qid}] Pergunta de formulário") == qid
    assert "Em ter." not in extract_clean_email_reply(raw_reply)

    outcome = qa.apply_user_reply(f"Re: [VAGA-AGENT #Q{qid}] Pergunta de formulário", raw_reply)
    assert outcome is not None
    assert outcome["question_id"] == qid

    # Job automatically moves to READY_TO_RESUME and answer is memorized for future forms!
    assert db.get_job(job_id)["status"] == JobStatus.READY_TO_RESUME.value
    remembered = qa.lookup_answer("Você já trabalhou com Kubernetes em ambiente produtivo AWS?")
    assert remembered is not None and "Docker Compose" in remembered
