from pathlib import Path

from vaga_agent.config import load_settings
from vaga_agent.matcher import JobMatcher
from vaga_agent.models import JobPosting
from vaga_agent.resume_tailor import ResumeTailor


ROOT = Path(__file__).resolve().parents[1]


def test_tailor_generates_distinct_track_resumes_and_pdfs(tmp_path: Path):
    s = load_settings(ROOT)
    s.llm_provider = "offline"
    s.resumes_dir = tmp_path / "resumes"
    s.ensure_directories()

    matcher = JobMatcher(s)
    tailor = ResumeTailor(s)

    ai_job = JobPosting(
        external_id="t_ai",
        source="linkedin_posts",
        title="Estágio em IA Generativa e Automação Python",
        company="LabIA",
        location="Remoto",
        url="https://linkedin.com/posts/labia",
        description="Buscamos estagiário em IA, LLMs (Gemini/OpenAI), OCR, Python e Docker.",
        track_hint="ai",
    )
    data_job = JobPosting(
        external_id="t_data",
        source="linkedin_posts",
        title="Estágio em Análise de Dados e BI (SQL / Power BI)",
        company="MetricsCorp",
        location="Híbrido - Londrina, PR",
        url="https://linkedin.com/posts/metrics",
        description="Estágio em análise de dados com SQL, MySQL, PostgreSQL, Power BI e Excel.",
        track_hint="data",
    )

    ev_ai, _ = matcher.evaluate(ai_job)
    ev_data, _ = matcher.evaluate(data_job)

    res_ai = tailor.tailor_for_job(ai_job, ev_ai, job_id=1)
    res_data = tailor.tailor_for_job(data_job, ev_data, job_id=2)

    assert res_ai.track == "ai"
    assert res_data.track == "data"
    assert res_ai.headline != res_data.headline

    # Verify PDFs were rendered cleanly and have valid PDF header
    for res in (res_ai, res_data):
        pdf = Path(res.pdf_path)
        assert pdf.exists()
        raw = pdf.read_bytes()
        assert raw.startswith(b"%PDF-")
        assert len(raw) > 5000

    # Verify AI track and Data track select valid projects & distinct tailored focus
    assert len(res_ai.projects) >= 2
    assert len(res_data.projects) >= 2
    assert res_ai.skills[0]["items"] != res_data.skills[0]["items"] or res_ai.summary != res_data.summary
