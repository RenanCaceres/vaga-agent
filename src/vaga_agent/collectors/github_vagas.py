from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

import httpx

from ..config import Settings
from ..matcher import extract_external_apply_urls, extract_recruiter_emails, extract_requested_subject
from ..models import ApplyChannel, JobPosting
from .base import BaseCollector

logger = logging.getLogger(__name__)


def parse_github_issue(issue: dict, repo_full_name: str, track_hint: str) -> JobPosting | None:
    if "pull_request" in issue:
        return None
    title = (issue.get("title") or "").strip()
    body = (issue.get("body") or "").strip()
    url = (issue.get("html_url") or "").strip()
    if not title or not url:
        return None

    labels = [lbl.get("name", "") for lbl in issue.get("labels", [])]
    combined = f"{title}\nLabels: {', '.join(labels)}\n{body}"

    emails = extract_recruiter_emails(combined)
    ext_urls = extract_external_apply_urls(body, source_url=url)
    requested_subject = extract_requested_subject(body)

    recruiter_email = emails[0] if emails else ""
    apply_url = ext_urls[0] if ext_urls else url
    if recruiter_email and ext_urls:
        channel = ApplyChannel.BOTH
    elif recruiter_email:
        channel = ApplyChannel.EMAIL
    else:
        channel = ApplyChannel.EXTERNAL_LINK

    # Common pattern in Brazilian GitHub job boards: "[Remoto] Desenvolvedor Back-end Jr @ Empresa"
    company = "Não informada"
    m_at = re.search(r"(?:@|\bna\b|\bno\b)\s*([A-Za-z0-9À-ÿ][A-Za-z0-9À-ÿ\s.&\-]{1,45})$", title)
    if m_at:
        company = m_at.group(1).strip(" -|]")

    location = "Remoto" if "remoto" in combined.lower() else "Brasil"

    return JobPosting(
        external_id=f"gh_{repo_full_name}_{issue.get('number')}",
        source=f"github:{repo_full_name}",
        title=title,
        company=company,
        location=location,
        url=url,
        apply_url=apply_url,
        recruiter_email=recruiter_email,
        requested_email_subject=requested_subject,
        description=combined[:5000],
        track_hint=track_hint,
        apply_channel=channel,
    )


class GitHubVagasCollector(BaseCollector):
    """Collects open job issues from Brazilian tech GitHub boards (backend-br/vagas, dados-br/vagas, etc.)."""

    name = "github_vagas"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.queries_cfg = settings.load_search_queries()

    def collect(self) -> list[JobPosting]:
        repos = self.queries_cfg.get("github_job_repos", [])
        headers = {
            "User-Agent": "vaga-agent/1.0",
            "Accept": "application/vnd.github+json",
        }
        if self.settings.github_token:
            headers["Authorization"] = f"Bearer {self.settings.github_token}"

        postings: list[JobPosting] = []
        with httpx.Client(timeout=20.0, headers=headers) as client:
            for item in repos:
                owner = item["owner"]
                repo = item["repo"]
                track_hint = item.get("track_hint", "backend")
                url = f"https://api.github.com/repos/{owner}/{repo}/issues"
                try:
                    resp = client.get(url, params={"state": "open", "per_page": 25, "sort": "created", "direction": "desc"})
                    if resp.status_code != 200:
                        logger.warning("GitHub %s/%s returned %d", owner, repo, resp.status_code)
                        continue
                    cutoff = datetime.now(timezone.utc) - timedelta(days=30)
                    for issue in resp.json():
                        created_raw = str(issue.get("created_at") or "")
                        if created_raw:
                            try:
                                created_dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
                                if created_dt < cutoff:
                                    continue
                            except ValueError:
                                pass
                        jp = parse_github_issue(issue, f"{owner}/{repo}", track_hint)
                        if jp:
                            postings.append(jp)
                except Exception as exc:
                    logger.warning("Error collecting GitHub %s/%s: %s", owner, repo, exc)

        logger.info("GitHubVagasCollector collected %d open issues", len(postings))
        return postings
