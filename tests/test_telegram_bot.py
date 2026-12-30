from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from vaga_agent.config import load_settings
from vaga_agent.database import Database
from vaga_agent.models import JobPosting, JobStatus
from vaga_agent.qa_manager import QAManager
from vaga_agent.telegram_service import TELEGRAM_BOT_COMMANDS, TelegramService, _compact_url

ROOT = Path(__file__).resolve().parents[1]


def _make_env(tmp_path: Path):
    s = load_settings(ROOT)
    s.llm_provider = "offline"
    s.telegram_bot_token = "123456:TEST_TOKEN"
    s.telegram_chat_id = "99999"
    s.data_dir = tmp_path / "data"
    s.resumes_dir = tmp_path / "resumes"
    s.ensure_directories()
    db = Database(s.db_path)
    qa = QAManager(s, db)
    tg = TelegramService(s)
    return s, db, qa, tg


def test_register_bot_commands_sets_menu_button(tmp_path: Path):
    _, _, _, tg = _make_env(tmp_path)
    calls: list[tuple[str, dict]] = []

    class FakeResp:
        status_code = 200
        text = '{"ok": true}'

        def json(self):
            return {"ok": True}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None):
            calls.append((url, json or {}))
            return FakeResp()

    with patch("vaga_agent.telegram_service.httpx.Client", FakeClient):
        assert tg.register_bot_commands() is True

    assert any(url.endswith("/setMyCommands") and len(body.get("commands", [])) == len(TELEGRAM_BOT_COMMANDS) for url, body in calls)
    assert any(url.endswith("/setChatMenuButton") and body.get("menu_button", {}).get("type") == "commands" for url, body in calls)


def test_status_counts_applied_today_and_ignores_yesterday(tmp_path: Path):
    _, db, _, tg = _make_env(tmp_path)

    # 1 applied today via portal
    j1, _ = db.upsert_job(JobPosting(external_id="a1", source="gupy", title="Estágio IA Hoje", company="Alpha", location="Remoto", url="https://a.gupy.io/1"))
    db.update_job_status(j1, JobStatus.APPLIED_BROWSER, notes="ok", mark_applied=True)

    # 1 applied today via email
    j2, _ = db.upsert_job(JobPosting(external_id="a2", source="linkedin_posts", title="Dev Back-end Email", company="Beta", location="Remoto", url="https://linkedin.com/posts/2"))
    db.update_job_status(j2, JobStatus.APPLIED_EMAIL, notes="ok", mark_applied=True)

    # 1 applied 2 days ago (should count in acumulado, NOT in Aplicadas HOJE)
    j3, _ = db.upsert_job(JobPosting(external_id="a3", source="gupy", title="Estágio Antigo", company="Gamma", location="Remoto", url="https://g.gupy.io/3"))
    old_ts = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    with db._connect() as conn:
        conn.execute(
            "UPDATE jobs SET status = ?, applied_at = ?, updated_at = ? WHERE id = ?",
            (JobStatus.APPLIED_BROWSER.value, old_ts, old_ts, j3),
        )

    # 1 waiting human
    j4, _ = db.upsert_job(JobPosting(external_id="w1", source="manual_url", title="Estágio Agentes IA", company="MJV", location="Remoto", url="https://mjv.inhire.app/vagas/1"))
    db.update_job_status(j4, JobStatus.WAITING_HUMAN, notes="Turnstile no envio do CV")

    report = tg._format_status_report(db)
    assert "Aplicadas HOJE" in report
    assert ": 2 (1 portal · 1 e-mail)" in report
    assert "Estágio IA Hoje" in report
    assert "Dev Back-end Email" in report
    assert "Estágio Antigo" not in report
    assert "APLICADA_PORTAL: 2" in report
    assert "AGUARDANDO_HUMANO: 1" in report


def test_send_long_text_splits_without_truncation(tmp_path: Path):
    _, _, _, tg = _make_env(tmp_path)
    sent: list[str] = []
    tg.send_text_with_id = lambda text, reply_to_message_id=None, reply_markup=None: (sent.append(text) or len(sent))  # type: ignore

    big_text = "\n".join(f"• #{i} — Vaga de Desenvolvedor Júnior #{i} (Empresa {i}) https://example.com/vaga/{i}" for i in range(1, 120))
    assert len(big_text) > 8000
    ids = tg.send_long_text(big_text, chunk_size=3800)
    assert len(ids) >= 3
    assert all(len(c) <= 3800 for c in sent)
    assert "#119" in sent[-1]


def test_chatbot_reads_live_db_without_hijacking_open_qa(tmp_path: Path):
    _, db, qa, tg = _make_env(tmp_path)

    # Create a waiting-human job + a separate job with an open #Q question
    j_wait, _ = db.upsert_job(
        JobPosting(
            external_id="w10",
            source="manual_url",
            title="Estagiário(a) Agentes IA",
            company="MJV",
            location="Remoto",
            url="https://mjv.inhire.app/vagas/abc",
        )
    )
    db.update_job_status(j_wait, JobStatus.WAITING_HUMAN, notes="Cloudflare Turnstile no upload do CV.")

    j_qa, _ = db.upsert_job(
        JobPosting(
            external_id="q10",
            source="gupy",
            title="Dev Jr",
            company="Vetta",
            location="Remoto",
            url="https://vetta.gupy.io/jobs/1",
        )
    )
    db.update_job_status(j_qa, JobStatus.WAITING_QA)
    qid = db.create_pending_question(j_qa, "Qual foi seu último salário?", "qual_foi_seu_ultimo_salario")

    sent: list[str] = []
    tg.send_text_with_id = lambda text, reply_to_message_id=None, reply_markup=None: (sent.append(text) or 1)  # type: ignore
    tg.send_chat_action = lambda action="typing": None  # type: ignore

    # 1. Free-form conversational question with deterministic fallback (llm=None)
    tg._handle_chatbot_message("quais são as vagas aguardando humano?", db, llm=None, reply_to=10)
    assert len(sent) == 1
    assert "Estagiário(a) Agentes IA" in sent[0]
    assert "MJV" in sent[0]
    # Open #Q MUST remain untouched (never corrupted into qa_learned!)
    assert db.get_learned_answer("qual_foi_seu_ultimo_salario") is None
    assert len(db.list_open_questions()) == 1

    # 2. Grounded Gemini chatbot receives real SQLite context (including job #ID)
    fake_llm = MagicMock()
    fake_llm.is_available = True
    fake_llm.complete_text.return_value = "A vaga #1 (MJV) pausou por causa do Turnstile."
    sent.clear()
    tg._handle_chatbot_message(f"por que a vaga #{j_wait} parou?", db, llm=fake_llm, reply_to=11)
    assert len(sent) == 1
    assert "Turnstile" in sent[0]
    _, user_prompt = fake_llm.complete_text.call_args.args[:2]
    assert "Estagiário(a) Agentes IA" in user_prompt
    assert "DETALHES DAS VAGAS CITADAS" in user_prompt
    assert db.get_learned_answer("qual_foi_seu_ultimo_salario") is None

    # 3. Explicit #Q reply still works as expected
    matched_qid, ans = tg._match_reply_to_question(f"#Q{qid} R$ 1.800", {"text": f"#Q{qid} R$ 1.800"}, db)
    assert matched_qid == qid
    assert ans == "R$ 1.800"


def test_compact_indeed_url():
    noisy = "https://br.indeed.com/rc/clk/dl?jk=78a4fe3988d27f41&from=ja&qd=HUGE_TOKEN_123456"
    assert _compact_url(noisy) == "https://br.indeed.com/viewjob?jk=78a4fe3988d27f41"
    normal = "https://mjv.inhire.app/vagas/abc?source=linkedin"
    assert _compact_url(normal) == normal
