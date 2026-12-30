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


def test_telegram_interactive_qa_swipe_reply_memorizes_and_unlocks_multiple_jobs(tmp_path: Path):
    from vaga_agent.browser_lock import is_manual_control_active
    from vaga_agent.telegram_service import TelegramService

    s = load_settings(ROOT)
    s.llm_provider = "offline"
    s.data_dir = tmp_path / "data"
    s.ensure_directories()
    s.telegram_bot_token = "fake-token"
    s.telegram_chat_id = "123456"

    db = Database(tmp_path / "tg_qa.db")
    qa = QAManager(s, db)
    tg = TelegramService(s)

    j1, _ = db.upsert_job(
        JobPosting(external_id="gupy_a", source="gupy_search", title="Estágio IA A", company="EmpA", url="https://a.gupy.io/jobs/1")
    )
    j2, _ = db.upsert_job(
        JobPosting(external_id="gupy_b", source="gupy_search", title="Estágio IA B", company="EmpB", url="https://b.gupy.io/jobs/2")
    )

    q_text = "Você tem disponibilidade para estagiar 30h semanais no período da manhã?"
    q1 = qa.register_unknown_question(j1, q_text, options=["Sim", "Não"])
    q2 = qa.register_unknown_question(j2, q_text, options=["Sim", "Não"])
    db.set_question_telegram_message_id(q1, 9001)

    # Swipe-to-reply matches exact question via telegram_message_id!
    matched_id, clean = tg._match_reply_to_question("Sim", {"reply_to_message": {"message_id": 9001}}, db)
    assert matched_id == q1 and clean == "Sim"

    res = qa.apply_direct_answer(matched_id, clean)
    assert res is not None and res["answer"] == "Sim"

    # BOTH jobs waiting on the same question are automatically unlocked & answer is stored forever in qa_learned!
    assert db.get_job(j1)["status"] == JobStatus.READY_TO_RESUME.value
    assert db.get_job(j2)["status"] == JobStatus.READY_TO_RESUME.value
    assert qa.lookup_answer(q_text) == "Sim"

    # Explicit `#Q<id>` syntax works even with multiple open questions
    q3 = qa.register_unknown_question(j1, "Qual seu nível em TypeScript?", options=["Básico", "Intermediário"])
    mid3, ans3 = tg._match_reply_to_question(f"#Q{q3} Intermediário", {}, db)
    assert mid3 == q3 and ans3 == "Intermediário"

    # Remote /pausar and /retomar commands toggle MANUAL_CONTROL.lock cleanly
    sent_payloads: list[tuple[str, dict | None]] = []
    tg.send_text_with_id = lambda text, reply_to_message_id=None, reply_markup=None: (sent_payloads.append((text, reply_markup)), len(sent_payloads) + 500)[1]  # type: ignore[method-assign]
    tg._answer_callback_query = lambda cb_id, text="": None  # type: ignore[method-assign]
    tg._clear_inline_keyboard = lambda mid: None  # type: ignore[method-assign]
    assert is_manual_control_active(s.data_dir) is False
    tg._handle_command("/pausar", db, None)
    assert is_manual_control_active(s.data_dir) is True
    tg._handle_command("/retomar", db, None)
    assert is_manual_control_active(s.data_dir) is False

    # Clicking "💬 Responder" (`qa_reply:<qid>`) opens Telegram native ForceReply linked to #Q<qid>!
    tg._handle_callback_query(
        {"id": "cb_rep", "data": f"qa_reply:{q3}", "message": {"message_id": 700, "chat": {"id": 123456}}},
        "123456",
        db,
        qa=qa,
    )
    assert any(rm and rm.get("force_reply") is True for _, rm in sent_payloads)

    # Clicking 1-click option button (`qa_opt:<qid>:1`) immediately saves to SQLite & resolves the question!
    res_opt = tg._handle_callback_query(
        {"id": "cb_opt", "data": f"qa_opt:{q3}:1", "message": {"message_id": 700, "chat": {"id": 123456}}},
        "123456",
        db,
        qa=qa,
    )
    assert res_opt is not None and res_opt["answer"] == "Intermediário"
    assert qa.lookup_answer("Qual seu nível em TypeScript?") == "Intermediário"

    # Unrelated conversational message (NOT replying to #Q and NOT prefixed with #Q) must NEVER be saved as an answer!
    q4 = qa.register_unknown_question(j1, "Disciplina *")
    m_none, a_none = tg._match_reply_to_question("E pq foi descartada?", {}, db)
    assert m_none is None and a_none == ""
    assert qa.lookup_answer("Disciplina *") is None
    assert db.get_pending_question(q4)["status"] == "OPEN"
