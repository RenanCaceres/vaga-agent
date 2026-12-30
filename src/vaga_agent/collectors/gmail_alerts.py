from __future__ import annotations

import hashlib
import logging
import re
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from ..config import Settings
from ..database import Database
from ..email_service import EmailService
from ..models import ApplyChannel, JobPosting
from .base import BaseCollector

logger = logging.getLogger(__name__)

JOB_URL_HINTS = (
    "linkedin.com/comm/jobs/view/",
    "linkedin.com/jobs/view/",
    "gupy.io/jobs/",
    "greenhouse.io/",
    "lever.co/",
    "ashbyhq.com/",
    "programathor.com.br/jobs/",
    "geekhunter.com.br/vagas/",
    "indeed.com/viewjob",
    "indeed.com/rc/clk",
    "br.indeed.com/viewjob",
    "br.indeed.com/rc/clk",
    "glassdoor.com.br/job-listing",
    "glassdoor.com/job-listing",
)

IGNORED_ANCHOR_PHRASES = (
    "ver vaga",
    "candidatar-se",
    "apply",
    "view job",
    "ver todas as vagas",
    "ver mais vagas",
    "achar vagas",
    "acessar",
    "entrar",
    "login",
    "gerenciar",
    "alerta de vaga",
    "desde ontem",
    "últimos 7 dias",
    "ultimos 7 dias",
    "cancelar inscrição",
    "descadastrar",
    "unsubscribe",
    "política de privacidade",
    "termos de uso",
    "saiba mais",
)


def parse_job_alert_html(subject: str, html_body: str, sender: str = "") -> list[JobPosting]:
    """Parses official job alert emails (LinkedIn Job Alerts, Indeed, Glassdoor, Programathor, etc.)."""
    soup = BeautifulSoup(html_body or "", "lxml")
    postings: list[JobPosting] = []
    seen: set[str] = set()

    source_tag = "gmail_linkedin_alert" if "linkedin" in (sender + subject).lower() else "gmail_job_alert"

    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        low_href = href.lower()
        if not any(hint in low_href for hint in JOB_URL_HINTS):
            continue
        # Strip tracking query params for clean dedup on LinkedIn and Indeed job URLs
        parsed = urlparse(href)
        if "linkedin.com" in low_href:
            clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        elif "indeed.com" in low_href:
            jk = (parse_qs(parsed.query).get("jk") or [""])[0]
            clean_url = f"{parsed.scheme}://{parsed.netloc}/viewjob?jk={jk}" if jk else href
        else:
            clean_url = href
        if clean_url in seen:
            continue

        title = re.sub(r"\s+", " ", anchor.get_text(" ", strip=True))
        title_low = title.lower()
        if len(title) < 8 or any(bad in title_low for bad in IGNORED_ANCHOR_PHRASES):
            continue

        seen.add(clean_url)
        parent_text = re.sub(r"\s+", " ", anchor.parent.get_text(" ", strip=True)) if anchor.parent else title
        company = "Via Alerta de Vaga"
        if title in parent_text:
            remainder = parent_text.replace(title, "").strip(" ·-|\n")
            if 2 <= len(remainder) <= 80:
                company = remainder

        ext_id = "alert_" + hashlib.sha256(clean_url.encode("utf-8")).hexdigest()[:16]
        postings.append(
            JobPosting(
                external_id=ext_id,
                source=source_tag,
                title=title[:120],
                company=company,
                location="Conforme anúncio",
                url=clean_url,
                apply_url=clean_url,
                description=f"Alerta oficial recebido por e-mail ({subject}). Contexto: {parent_text}",
                apply_channel=ApplyChannel.EXTERNAL_LINK,
            )
        )

    return postings


class GmailJobAlertsCollector(BaseCollector):
    """Reads official LinkedIn / job-board alert emails from Gmail IMAP with zero account-ban risk."""

    name = "gmail_alerts"

    def __init__(self, settings: Settings, db: Database, email_service: EmailService) -> None:
        self.settings = settings
        self.db = db
        self.email_service = email_service

    def collect(self) -> list[JobPosting]:
        if not self.email_service.is_configured:
            return []
        emails = self.email_service.fetch_job_alert_emails(self.db)
        postings: list[JobPosting] = []
        for msg in emails:
            extracted = parse_job_alert_html(msg["subject"], msg["html"] or msg["text"], msg["sender"])
            postings.extend(extracted)
            self.db.mark_email_processed(msg["message_id"], "job_alert")
        logger.info("GmailJobAlertsCollector extracted %d jobs from %d alert emails", len(postings), len(emails))
        return postings
