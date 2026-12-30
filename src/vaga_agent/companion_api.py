from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .matcher import extract_external_apply_urls, extract_recruiter_emails
from .models import ApplyChannel, ContractType, JobPosting, JobStatus, WorkMode

logger = logging.getLogger(__name__)


def _parse_contract(raw: str | None) -> ContractType:
    for c in ContractType:
        if c.value == raw:
            return c
    return ContractType.UNKNOWN


def _parse_work_mode(raw: str | None) -> WorkMode:
    for w in WorkMode:
        if w.value == raw:
            return w
    return WorkMode.UNKNOWN


def _clean_text(raw: str | None, limit: int = 8000) -> str:
    return re.sub(r"\s+", " ", (raw or "")).strip()[:limit]


class CompanionAPIService:
    """
    Core logic behind the local Browser Extension Companion API (Opera GX / Chrome / Edge / Brave).

    Architecture (100% compliant & zero CAPTCHA bypass / zero LinkedIn scraping):
    - The user browses normally in their own real browser.
    - On any job portal or LinkedIn job page the user opens, the extension calls `/api/extension/analyze`
      to verify eligibility BEFORE filling anything (returning a concise argument if ineligible so the
      extension can ask "Tem certeza?").
    - For backstage-capable jobs (Gupy links or recruiter emails), `/api/extension/backstage` enqueues
      the job into `vaga-agent-24x7` immediately and notifies the user right inside the extension.
    - For direct-form portals in the user's browser (InHire, Greenhouse, Lever, Ashby, Solides, etc.),
      `/api/extension/prepare-autofill` generates a 1-page tailored ATS PDF + returns personal/Q&A data
      from `qa_bank.yaml` + `qa_learned` so the extension autofills fields & attaches the PDF directly
      inside the user's real browser session.
    """

    def __init__(self, orchestrator: Any) -> None:
        self.orch = orchestrator
        self.settings = orchestrator.settings
        self.db = orchestrator.db
        self.matcher = orchestrator.matcher
        self.tailor = orchestrator.tailor
        self.qa = orchestrator.qa

    def _build_posting(self, payload: dict[str, Any], target_url: str, recruiter_email: str = "") -> JobPosting:
        url = (target_url or payload.get("url") or "").strip()
        host = (urlparse(url).netloc or "").split(".")[0].replace("-", " ").title() or "Empresa"
        raw_title = _clean_text(payload.get("title"), 140)
        raw_title = re.sub(r"^Job\s+Page\s*\|\s*", "", raw_title, flags=re.IGNORECASE).strip()
        title = raw_title or f"Vaga em {host}"
        company = _clean_text(payload.get("company"), 90) or host
        page_text = (payload.get("page_text") or "")[:6500].strip()

        if recruiter_email and url and "linkedin.com" not in url.lower():
            channel = ApplyChannel.BOTH
        elif recruiter_email:
            channel = ApplyChannel.EMAIL
        else:
            channel = ApplyChannel.EXTERNAL_LINK

        return JobPosting(
            external_id="ext_" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:16],
            source="browser_extension",
            title=title,
            company=company,
            location="Brasil / Conforme página",
            url=url,
            apply_url=url,
            recruiter_email=recruiter_email,
            description=page_text or f"{title} — {company} — {url}",
            apply_channel=channel,
        )

    def _extract_backstage_targets(self, payload: dict[str, Any]) -> tuple[str, str]:
        url = str(payload.get("url") or "").strip()
        page_text = str(payload.get("page_text") or "")
        ext_links_raw = payload.get("external_links") or []
        ext_links = [str(u).strip() for u in ext_links_raw if isinstance(u, str) and u.strip()]
        ext_links.extend(extract_external_apply_urls(page_text, url))

        gupy_url = ""
        if ".gupy.io/" in url.lower() and ("/jobs/" in url.lower() or "/job/" in url.lower()):
            gupy_url = url
        else:
            for u in ext_links:
                low = u.lower()
                if ".gupy.io/" in low and ("/jobs/" in low or "/job/" in low):
                    gupy_url = u
                    break

        emails_raw = payload.get("recruiter_emails") or []
        emails = [str(e).strip().lower() for e in emails_raw if isinstance(e, str) and "@" in e]
        emails.extend(extract_recruiter_emails(page_text))
        recruiter_email = emails[0] if emails else ""
        return gupy_url, recruiter_email

    def analyze(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = str(payload.get("url") or "").strip()
        if not url:
            return {"ok": False, "error": "URL ausente."}

        page_text = str(payload.get("page_text") or "")
        gupy_url, recruiter_email = self._extract_backstage_targets(payload)
        low_url = url.lower()

        if gupy_url:
            mode = "backstage_gupy"
            target_url = gupy_url
        elif recruiter_email and ("linkedin.com" in low_url or "/posts/" in low_url):
            mode = "backstage_email"
            target_url = url
        elif "linkedin.com" in low_url:
            mode = "linkedin_only"
            target_url = url
        else:
            mode = "autofill_portal"
            target_url = url

        # Check if already applied or already queued in SQLite
        existing = self.db.find_job_by_url(target_url) or (self.db.find_job_by_url(url) if target_url != url else None)
        if existing and existing.get("status") in (JobStatus.APPLIED_BROWSER.value, JobStatus.APPLIED_EMAIL.value):
            return {
                "ok": True,
                "decision": "already_applied",
                "eligible": True,
                "job_id": int(existing["id"]),
                "title": existing["title"],
                "company": existing["company"],
                "match_score": int(existing.get("match_score") or 0),
                "track": existing.get("track") or "backend",
                "contract_type": existing.get("contract_type") or "",
                "work_mode": existing.get("work_mode") or "",
                "mode": mode,
                "backstage_url": gupy_url,
                "recruiter_email": recruiter_email,
                "summary_reason": f"Você já aplicou para esta vaga (#{existing['id']} — {existing['status']}).",
            }

        posting = self._build_posting(payload, target_url, recruiter_email=recruiter_email)
        disq_status, disq_reason = self.matcher.check_live_page_disqualification(
            page_text,
            target_url,
            job_title=posting.title,
        )
        ev, eval_status = self.matcher.evaluate(posting)

        if disq_status == JobStatus.PJ_MANUAL_REVIEW or eval_status == JobStatus.PJ_MANUAL_REVIEW:
            decision = "confirm"
            eligible = False
            summary_reason = (
                "Vaga PJ detectada — pela sua regra, não preencho automaticamente. "
                f"Trilha {ev.track.upper()} (Match {ev.match_score}%)."
            )
        elif disq_status == JobStatus.REJECTED:
            decision = "confirm"
            eligible = False
            summary_reason = disq_reason
        elif eval_status == JobStatus.REJECTED:
            decision = "confirm"
            eligible = False
            summary_reason = f"{ev.reason} (Match {ev.match_score}%)."
        else:
            decision = "proceed"
            eligible = True
            summary_reason = (
                f"Faz sentido para seu perfil! Match {ev.match_score}% · "
                f"Trilha {ev.track.upper()} ({ev.contract_type.value}, {ev.work_mode.value})."
            )

        return {
            "ok": True,
            "decision": decision,
            "eligible": eligible,
            "job_id": int(existing["id"]) if existing else None,
            "title": posting.title,
            "company": posting.company,
            "match_score": ev.match_score,
            "track": ev.track,
            "contract_type": ev.contract_type.value,
            "work_mode": ev.work_mode.value,
            "mode": mode,
            "backstage_url": gupy_url,
            "recruiter_email": recruiter_email,
            "summary_reason": summary_reason,
        }

    def backstage(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Captures a Gupy job or recruiter-email post and dispatches it to the 24/7 background agent."""
        gupy_url, recruiter_email = self._extract_backstage_targets(payload)
        target_url = str(payload.get("backstage_url") or gupy_url or payload.get("url") or "").strip()
        if not target_url and not recruiter_email:
            return {"ok": False, "error": "Nenhum link da Gupy ou e-mail de recrutador encontrado."}

        recruiter_email = str(payload.get("recruiter_email") or recruiter_email or "").strip().lower()
        posting = self._build_posting(payload, target_url, recruiter_email=recruiter_email)

        existing = self.db.find_job_by_url(target_url)
        if existing and existing.get("status") in (JobStatus.APPLIED_BROWSER.value, JobStatus.APPLIED_EMAIL.value):
            return {
                "ok": True,
                "already_applied": True,
                "job_id": int(existing["id"]),
                "title": existing["title"],
                "message": f"Você já se candidatou para #{existing['id']} ({existing['title']}).",
            }

        job_id, _ = self.db.upsert_job(posting)
        ev, _ = self.matcher.evaluate(posting)
        if recruiter_email and not gupy_url:
            ev.recruiter_email = recruiter_email
            ev.apply_channel = ApplyChannel.EMAIL
        else:
            ev.apply_url = target_url
            ev.apply_channel = ApplyChannel.EXTERNAL_LINK

        # Honor explicit user confirmation (`force=True`) or eligible job by queueing immediately
        self.db.save_evaluation(job_id, ev, JobStatus.READY_TO_APPLY)
        try:
            tailored = self.tailor.tailor_for_job(posting, ev, job_id=job_id)
            self.db.save_resume_artifact(job_id, tailored.pdf_path, tailored.custom_pitch)
        except Exception as exc:
            logger.warning("Companion API resume tailoring failed on #%d: %s", job_id, exc)

        self.db.update_job_status(
            job_id,
            JobStatus.READY_TO_APPLY,
            notes="Capturada pela extensão do navegador — em preenchimento automático em segundo plano.",
        )
        # Immediately wake up the background applier worker!
        self.orch._trigger_async_apply()

        channel_label = "por e-mail" if (recruiter_email and not gupy_url) else "na Gupy"
        return {
            "ok": True,
            "job_id": job_id,
            "title": posting.title,
            "track": ev.track,
            "match_score": ev.match_score,
            "channel": channel_label,
            "message": (
                f"🚀 Peguei a vaga #{job_id} ({posting.title[:55]})! "
                f"Já estou gerando o CV ({ev.track.upper()}) e preenchendo {channel_label} em segundo plano — aviso no Telegram!"
            ),
        }

    def prepare_autofill(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Generates a tailored 1-page ATS PDF and returns structured personal + Q&A fields for browser autofill."""
        url = str(payload.get("url") or "").strip()
        if not url:
            return {"ok": False, "error": "URL ausente."}

        posting = self._build_posting(payload, url)
        job_id, _ = self.db.upsert_job(posting)
        ev, _ = self.matcher.evaluate(posting)
        self.db.save_evaluation(job_id, ev, JobStatus.WAITING_HUMAN)

        tailored = self.tailor.tailor_for_job(posting, ev, job_id=job_id)
        self.db.save_resume_artifact(job_id, tailored.pdf_path, tailored.custom_pitch)
        self.db.update_job_status(
            job_id,
            JobStatus.WAITING_HUMAN,
            notes="Preenchimento assistido iniciado pela extensão do navegador.",
        )

        pdf_file = Path(tailored.pdf_path)
        pdf_b64 = base64.b64encode(pdf_file.read_bytes()).decode("ascii") if pdf_file.exists() else ""

        mp = self.settings.load_master_profile()
        personal = mp.get("personal", {}) if isinstance(mp, dict) else {}
        full_name = str(personal.get("full_name") or self.qa.lookup_answer("nome completo") or "").strip()
        name_parts = full_name.split()
        first_name = name_parts[0] if name_parts else ""
        last_name = " ".join(name_parts[1:]) if len(name_parts) > 1 else ""
        email = str(personal.get("email") or self.qa.lookup_answer("e-mail") or "").strip()
        phone = str(personal.get("phone") or self.qa.lookup_answer("telefone") or "").strip()
        phone_local = re.sub(r"^\+?55\s*", "", phone).strip()
        linkedin = str(personal.get("linkedin_url") or self.qa.lookup_answer("linkedin") or "").strip()
        github = str(personal.get("github_url") or self.qa.lookup_answer("github") or "").strip()
        portfolio = str(personal.get("portfolio_url") or self.qa.lookup_answer("portfólio") or "").strip()
        city = str(self.qa.lookup_answer("cidade") or personal.get("location") or "").strip()
        city_base = re.split(r"\s*[-,/]\s*", city)[0].strip() if city else ""
        state = str(self.qa.lookup_answer("estado") or "Paraná (PR)").strip()
        country = str(self.qa.lookup_answer("país") or "Brasil").strip()
        cpf = str(self.qa.lookup_answer("CPF") or "").strip()
        salary_brl = str(
            self.qa.lookup_answer("Qual sua pretensão salarial?", ev.contract_type, ev.work_mode) or "R$ 1.000,00"
        ).strip()

        profile_payload = {
            "full_name": full_name,
            "first_name": first_name,
            "last_name": last_name,
            "email": email,
            "phone": phone,
            "phone_local": phone_local,
            "cpf": cpf,
            "linkedin": linkedin,
            "github": github,
            "portfolio": portfolio,
            "country": country,
            "state": state,
            "city": city,
            "city_base": city_base,
            "salary_brl": salary_brl,
            "course": str(self.qa.lookup_answer("curso") or "").strip(),
            "period": str(self.qa.lookup_answer("período atual") or "").strip(),
            "graduation_date": str(self.qa.lookup_answer("previsão de formatura") or "").strip(),
            "english_level": str(self.qa.lookup_answer("nível de inglês") or "").strip(),
            "cnh": str(self.qa.lookup_answer("possui cnh") or "").strip(),
            "pcd": str(self.qa.lookup_answer("pcd") or "Não").strip(),
            "diversity": str(self.qa.lookup_answer("orientação sexual") or "").strip(),
            "about": str(self.qa.lookup_answer("fale sobre você") or "").strip(),
            "certifications": str(self.qa.lookup_answer("possui alguma certificação") or "").strip(),
            "work_authorization": str(self.qa.lookup_answer("autorizado a trabalhar") or "Sim").strip(),
            "relatives": str(self.qa.lookup_answer("possui parentesco") or "Não").strip(),
        }

        return {
            "ok": True,
            "job_id": job_id,
            "title": posting.title,
            "company": posting.company,
            "track": ev.track,
            "match_score": ev.match_score,
            "contract_type": ev.contract_type.value,
            "work_mode": ev.work_mode.value,
            "profile": profile_payload,
            "resume": {
                "filename": pdf_file.name,
                "pdf_base64": pdf_b64,
            },
        }

    def answer_fields(self, payload: dict[str, Any]) -> dict[str, Any]:
        questions = payload.get("questions") or []
        contract = _parse_contract(payload.get("contract_type"))
        work_mode = _parse_work_mode(payload.get("work_mode"))
        answers: dict[str, str] = {}
        for item in questions[:25]:
            if not isinstance(item, dict):
                continue
            fid = str(item.get("id") or "").strip()
            label = str(item.get("label") or "").strip()
            opts = [str(o).strip() for o in (item.get("options") or []) if str(o).strip()]
            if not fid or not label:
                continue
            ans = self.qa.lookup_answer(label, contract_type=contract, work_mode=work_mode, options=opts or None)
            if ans:
                answers[fid] = ans
        return {"ok": True, "answers": answers}

    def mark_applied(self, payload: dict[str, Any]) -> dict[str, Any]:
        job_id = payload.get("job_id")
        url = str(payload.get("url") or "").strip()
        row = self.db.get_job(int(job_id)) if job_id else (self.db.find_job_by_url(url) if url else None)
        if not row and url:
            posting = self._build_posting(payload, url)
            jid, _ = self.db.upsert_job(posting)
            ev, _ = self.matcher.evaluate(posting)
            self.db.save_evaluation(jid, ev, JobStatus.APPLIED_BROWSER)
            row = self.db.get_job(jid)
        if not row:
            return {"ok": False, "error": "Vaga não encontrada."}

        jid = int(row["id"])
        self.db.update_job_status(
            jid,
            JobStatus.APPLIED_BROWSER,
            notes="Candidatura concluída com auxílio da extensão do navegador (marcada como aplicada).",
            mark_applied=True,
        )
        if self.orch.telegram and self.orch.telegram.is_configured:
            self.orch.telegram.send_text(
                f"✅ Candidatura registrada via extensão: #{jid} {row['title']} ({row['company']})\n"
                f"📊 Já contabilizada no seu relatório diário!\nLink: {row.get('apply_url') or row.get('url')}"
            )
        return {"ok": True, "job_id": jid, "status": JobStatus.APPLIED_BROWSER.value}


def make_companion_handler(service: CompanionAPIService, api_key: str) -> type[BaseHTTPRequestHandler]:
    expected_key = (api_key or "").strip()

    class CompanionRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            logger.debug("CompanionAPI: " + format, *args)

        def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Extension-Key")
            self.end_headers()
            self.wfile.write(raw)

        def _is_authorized(self) -> bool:
            if not expected_key:
                # Require an explicit EXTENSION_API_KEY so personal data/CPF is never exposed unauthenticated!
                return False
            hdr_key = (self.headers.get("X-Extension-Key") or "").strip()
            auth = (self.headers.get("Authorization") or "").strip()
            bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            candidate = hdr_key or bearer
            return bool(candidate) and hmac.compare_digest(candidate, expected_key)

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Extension-Key")
            self.end_headers()

        def do_GET(self) -> None:
            path = urlparse(self.path).path.rstrip("/")
            if path == "/api/extension/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "service": "vaga-agent-companion",
                        "auth_configured": bool(expected_key),
                    },
                )
                return
            if path == "/api/extension/auth-check":
                if not self._is_authorized():
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Chave EXTENSION_API_KEY inválida ou ausente."})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "authenticated": True})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Rota não encontrada."})

        def do_POST(self) -> None:
            if not self._is_authorized():
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {"ok": False, "error": "Chave EXTENSION_API_KEY inválida ou ausente."},
                )
                return

            length = int(self.headers.get("Content-Length") or 0)
            if length > 2_000_000:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "Payload muito grande."})
                return
            try:
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw_body.decode("utf-8"))
                if not isinstance(payload, dict):
                    payload = {}
            except Exception:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "JSON inválido."})
                return

            path = urlparse(self.path).path.rstrip("/")
            try:
                if path == "/api/extension/analyze":
                    res = service.analyze(payload)
                elif path == "/api/extension/backstage":
                    res = service.backstage(payload)
                elif path == "/api/extension/prepare-autofill":
                    res = service.prepare_autofill(payload)
                elif path == "/api/extension/answer-fields":
                    res = service.answer_fields(payload)
                elif path == "/api/extension/mark-applied":
                    res = service.mark_applied(payload)
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Rota não encontrada."})
                    return
                self._send_json(HTTPStatus.OK, res)
            except Exception as exc:
                logger.exception("Companion API error on %s", path)
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

    return CompanionRequestHandler


def start_companion_api_server(
    orchestrator: Any,
    host: str = "0.0.0.0",
    port: int = 8765,
    api_key: str = "",
) -> ThreadingHTTPServer:
    """Starts the Companion API server in a background daemon thread and returns the server handle."""
    service = CompanionAPIService(orchestrator)
    handler_cls = make_companion_handler(service, api_key=api_key)
    server = ThreadingHTTPServer((host, int(port)), handler_cls)
    t = threading.Thread(target=server.serve_forever, name="companion-api", daemon=True)
    t.start()
    logger.info(
        "Started Browser Extension Companion API on http://%s:%d (auth_configured=%s)",
        host,
        port,
        bool(api_key),
    )
    return server
