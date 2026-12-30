from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from vaga_agent.companion_api import CompanionAPIService, start_companion_api_server
from vaga_agent.config import load_settings
from vaga_agent.database import Database
from vaga_agent.matcher import JobMatcher
from vaga_agent.models import JobStatus
from vaga_agent.resume_tailor import ResumeTailor
from vaga_agent.qa_manager import QAManager


ROOT = Path(__file__).resolve().parents[1]


class _StubOrch:
    def __init__(self, tmp_path: Path):
        self.settings = load_settings(ROOT)
        self.settings.llm_provider = "offline"
        self.settings.dry_run = True
        self.settings.data_dir = tmp_path / "data"
        self.settings.resumes_dir = tmp_path / "resumes"
        self.settings.ensure_directories()
        self.db = Database(tmp_path / "ext.db")
        self.matcher = JobMatcher(self.settings, db=self.db)
        self.tailor = ResumeTailor(self.settings)
        self.qa = QAManager(self.settings, self.db)
        self.telegram = None
        self.async_apply_calls = 0

    def _trigger_async_apply(self) -> None:
        self.async_apply_calls += 1


def test_companion_analyze_proceeds_on_eligible_and_confirms_on_ineligible(tmp_path: Path):
    orch = _StubOrch(tmp_path)
    svc = CompanionAPIService(orch)

    # 1. Eligible remote AI internship on InHire -> decision="proceed", mode="autofill_portal"
    ok_res = svc.analyze(
        {
            "url": "https://liber.inhire.app/vagas/123/estagio-em-ia",
            "title": "Estágio em IA (Automações e Agentes)",
            "company": "Líber",
            "page_text": "Estágio em IA (Automações e Agentes)\nRemota BR\nPython, LLMs (Gemini, OpenAI), automação e agentes.",
        }
    )
    assert ok_res["ok"] is True
    assert ok_res["decision"] == "proceed"
    assert ok_res["mode"] == "autofill_portal"
    assert ok_res["track"] == "ai"

    # 2. Distant Presencial São Paulo -> decision="confirm" with concise explanation!
    sp_res = svc.analyze(
        {
            "url": "https://empresa.inhire.app/vagas/456/estagio-backend",
            "title": "Estágio Back-end",
            "company": "EmpresaSP",
            "page_text": "Estágio Back-end\nSão Paulo - SP\nPresencial\nPython e SQL.",
        }
    )
    assert sp_res["ok"] is True
    assert sp_res["decision"] == "confirm"
    assert "Presencial" in sp_res["summary_reason"]

    # 3. Senior role -> decision="confirm"
    sr_res = svc.analyze(
        {
            "url": "https://vetta.gupy.io/jobs/999",
            "title": "Engenheiro de IA Sênior",
            "company": "Vetta",
            "page_text": "Engenheiro de IA Sênior\nRemoto\nPython, LLMs.",
        }
    )
    assert sr_res["ok"] is True
    assert sr_res["decision"] == "confirm"
    assert sr_res["mode"] == "backstage_gupy"

    # 4. LinkedIn page containing an external Gupy job link -> mode="backstage_gupy" + decision="proceed"
    li_gupy = svc.analyze(
        {
            "url": "https://www.linkedin.com/jobs/view/123456/",
            "title": "Estágio em Back-end Node.js e IA",
            "company": "TechBR",
            "page_text": "Estágio Back-end Remoto Brasil — Node.js, Python, PostgreSQL, Docker, Gemini.",
            "external_links": ["https://techbr.gupy.io/jobs/777888"],
        }
    )
    assert li_gupy["decision"] == "proceed"
    assert li_gupy["mode"] == "backstage_gupy"
    assert li_gupy["backstage_url"] == "https://techbr.gupy.io/jobs/777888"

    # 5. LinkedIn Presencial job in Londrina with "Presencial / Híbrido / Remoto" filter bar or global footer -> Presencial!
    amcor = svc.analyze(
        {
            "url": "https://www.linkedin.com/jobs/view/999/",
            "title": "Estagiário(a) de TI",
            "company": "Amcor",
            "page_text": (
                "Presencial Híbrido Remoto\n"
                "Estagiário(a) de TI\nAmcor · Londrina, Paraná, Brasil (Presencial)\n"
                "Local: Londrina\nTipo de vaga: Presencial\n"
                "Suporte de TI, SQL, Python, automação e dados.\n"
                "About Amcor: global company with hybrid and remote teams worldwide."
            ),
        }
    )
    assert amcor["work_mode"] == "Presencial"
    assert amcor["decision"] == "proceed"


def test_companion_backstage_prepare_autofill_and_mark_applied(tmp_path: Path):
    orch = _StubOrch(tmp_path)
    svc = CompanionAPIService(orch)

    # 1. Backstage Gupy enqueue triggers async background apply!
    bg = svc.backstage(
        {
            "url": "https://techbr.gupy.io/jobs/777888",
            "title": "Estágio em IA e Python",
            "company": "TechBR",
            "page_text": "Estágio remoto em IA, Python, LLMs e Docker.",
        }
    )
    assert bg["ok"] is True
    assert orch.async_apply_calls == 1
    assert orch.db.get_job(bg["job_id"])["status"] == JobStatus.READY_TO_APPLY.value

    # 2. Prepare autofill generates real tailored PDF in base64 + returns profile fields & dynamic salary!
    prep = svc.prepare_autofill(
        {
            "url": "https://liber.inhire.app/vagas/123/estagio-em-ia",
            "title": "Estágio em IA (Automações e Agentes)",
            "company": "Líber",
            "page_text": "Estágio Remoto em IA, Python, Gemini, OpenAI, SQL.",
        }
    )
    assert prep["ok"] is True
    assert prep["profile"]["country"] == "Brasil"
    assert prep["profile"]["salary_brl"] == "R$ 1.000,00"
    assert prep["profile"]["first_name"] == "Renan"
    assert prep["profile"]["last_name"] == "Cáceres Anselmo"
    # Preferred/social name stays blank; Sobrenome returns only last_name
    ans = svc.answer_fields(
        {
            "questions": [
                {"id": "q1", "label": "Sobrenome *"},
                {"id": "q2", "label": "Nome de preferência"},
                {"id": "q3", "label": "Primeiro nome *"},
                {"id": "q4", "label": "Se sim, informe o e-mail corporativo da pessoa que te indicou!"},
                {"id": "q5", "label": "Qual seu grau de relação com a pessoa que te indicou?"},
                {"id": "q6", "label": "Se sim, informe o nome do colaborador que te indicou"},
                {"id": "q7", "label": "Você necessita de alguma adaptação ou recurso de acessibilidade para participar do processo seletivo?"},
                {"id": "q8", "label": "Consentimento - Diversidade e Inclusão (D&I) *"},
            ]
        }
    )
    assert ans["answers"]["q1"] == "Cáceres Anselmo"
    assert "q2" not in ans["answers"]
    assert ans["answers"]["q3"] == "Renan"
    # SAFETY: NEVER fill candidate's own email/name into referral / third-party / conditional 'Se sim' fields!
    assert "q4" not in ans["answers"]
    assert "q5" not in ans["answers"]
    assert "q6" not in ans["answers"]
    # Whole-word matching: "recurso" must NOT match "curso", and "Consentimento - Diversidade" must NOT return "Bissexual"!
    assert ans["answers"]["q7"] == "Não"
    assert ans["answers"]["q8"] == "Sim"
    pdf_bytes = base64.b64decode(prep["resume"]["pdf_base64"])
    assert pdf_bytes.startswith(b"%PDF")

    # 3. Mark applied moves job to APLICADA_PORTAL & subsequent analyze returns already_applied!
    mk = svc.mark_applied({"job_id": prep["job_id"]})
    assert mk["ok"] is True
    assert orch.db.get_job(prep["job_id"])["status"] == JobStatus.APPLIED_BROWSER.value

    recheck = svc.analyze({"url": "https://liber.inhire.app/vagas/123/estagio-em-ia", "title": "Estágio em IA", "page_text": ""})
    assert recheck["decision"] == "already_applied"


def test_companion_http_server_enforces_api_key_authentication(tmp_path: Path):
    orch = _StubOrch(tmp_path)
    secret = "test-super-secret-key-123"
    srv = start_companion_api_server(orch, host="127.0.0.1", port=0, api_key=secret)
    port = srv.server_address[1]
    try:
        # Health is open
        with urlopen(f"http://127.0.0.1:{port}/api/extension/health") as r:
            assert json.loads(r.read())["ok"] is True

        # Protected endpoint without key -> HTTP 401
        req_unauth = Request(f"http://127.0.0.1:{port}/api/extension/auth-check")
        try:
            urlopen(req_unauth)
            assert False, "Expected HTTP 401 without API key"
        except HTTPError as e:
            assert e.code == 401

        # Protected endpoint with valid key -> HTTP 200
        req_ok = Request(
            f"http://127.0.0.1:{port}/api/extension/auth-check",
            headers={"X-Extension-Key": secret},
        )
        with urlopen(req_ok) as r:
            assert json.loads(r.read())["authenticated"] is True
    finally:
        srv.shutdown()
        srv.server_close()
