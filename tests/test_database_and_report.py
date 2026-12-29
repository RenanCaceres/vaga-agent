from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from vaga_agent.appliers.email_applier import EmailApplier
from vaga_agent.config import load_settings
from vaga_agent.database import Database
from vaga_agent.email_service import EmailService
from vaga_agent.matcher import JobMatcher
from vaga_agent.models import JobPosting, JobStatus
from vaga_agent.reporter import DailyReporter
from vaga_agent.resume_tailor import ResumeTailor


ROOT = Path(__file__).resolve().parents[1]


def test_dedup_pj_safety_and_daily_report(tmp_path: Path):
    s = load_settings(ROOT)
    s.llm_provider = "offline"
    s.dry_run = True
    s.email_app_password = ""
    s.data_dir = tmp_path / "data"
    s.resumes_dir = tmp_path / "resumes"
    s.ensure_directories()

    db = Database(s.db_path)
    matcher = JobMatcher(s)
    tailor = ResumeTailor(s)
    email_svc = EmailService(s)
    applier = EmailApplier(s, db, email_svc)
    reporter = DailyReporter(s, db, email_svc)

    # 1. Estágio with recruiter email (dedup check)
    j1 = JobPosting(
        external_id="li_ok",
        source="linkedin_posts",
        title="Estágio em IA e Python",
        company="AlphaAI",
        location="Remoto",
        url="https://linkedin.com/posts/alpha-ai",
        description="Vaga de estágio remoto IA, Python, Gemini e Docker. Enviar CV para rh@alphaai.com.br",
        track_hint="ai",
    )
    id1, is_new_1 = db.upsert_job(j1)
    id1_dup, is_new_dup = db.upsert_job(j1)
    assert is_new_1 is True
    assert is_new_dup is False
    assert id1 == id1_dup

    ev1, st1 = matcher.evaluate(j1)
    db.save_evaluation(id1, ev1, st1)
    pdf1 = tailor.tailor_for_job(j1, ev1, job_id=id1)
    db.save_resume_artifact(id1, pdf1.pdf_path, pdf1.custom_pitch)
    applied_status = applier.apply(db.get_job(id1))
    assert applied_status == JobStatus.SIMULATED_DRY_RUN

    # 2. PJ job must NEVER be auto-applied even if someone passes it to EmailApplier
    j2 = JobPosting(
        external_id="gh_pj",
        source="github:backend-br/vagas",
        title="Dev Back-end Júnior PJ",
        company="BetaPJ",
        location="Remoto",
        url="https://github.com/backend-br/vagas/issues/999",
        description="Regime PJ. Node.js, PostgreSQL, Docker. Enviar para rh@betapj.com.br",
        track_hint="backend",
    )
    id2, _ = db.upsert_job(j2)
    ev2, st2 = matcher.evaluate(j2)
    assert st2 == JobStatus.PJ_MANUAL_REVIEW
    db.save_evaluation(id2, ev2, st2)
    assert applier.apply(db.get_job(id2)) == JobStatus.PJ_MANUAL_REVIEW

    # 3. Daily report groups both cleanly
    today_iso = datetime.now(ZoneInfo(s.timezone)).strftime("%Y-%m-%d")
    rep = reporter.build_report(day_iso=today_iso)
    assert rep["counts"]["applied"] == 1
    assert rep["counts"]["pj"] == 1
    assert Path(rep["report_file"]).exists()
    assert "AlphaAI" in rep["html"]
    assert "BetaPJ" in rep["html"]
