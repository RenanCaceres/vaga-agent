from __future__ import annotations

import hashlib
import logging

import httpx
from bs4 import BeautifulSoup

from ..config import Settings
from ..models import ApplyChannel, JobPosting
from .base import BaseCollector

logger = logging.getLogger(__name__)


def _html_to_text(raw: str) -> str:
    if not raw:
        return ""
    return BeautifulSoup(raw, "lxml").get_text(" ", strip=True)


class PublicJobAPIsCollector(BaseCollector):
    """Collects jobs from open/official job board APIs (Remotive, Arbeitnow, Adzuna BR, Jooble)."""

    name = "public_apis"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.queries_cfg = settings.load_search_queries()
        self.only_brazil = bool(settings.load_qa_bank().get("candidate_rules", {}).get("only_brazil_jobs", True))

    def collect(self) -> list[JobPosting]:
        jobs: list[JobPosting] = []
        # Remotive & Arbeitnow are predominantly international (US/EU) boards — skipped when only_brazil_jobs=true
        if not self.only_brazil:
            jobs.extend(self._collect_remotive())
            jobs.extend(self._collect_arbeitnow())
        if self.settings.adzuna_app_id and self.settings.adzuna_app_key:
            jobs.extend(self._collect_adzuna_br())
        if self.settings.jooble_api_key:
            jobs.extend(self._collect_jooble())
        logger.info("PublicJobAPIsCollector collected %d candidate postings (only_brazil=%s)", len(jobs), self.only_brazil)
        return jobs

    def _collect_remotive(self) -> list[JobPosting]:
        out: list[JobPosting] = []
        try:
            with httpx.Client(timeout=20.0) as client:
                resp = client.get("https://remotive.com/api/remote-jobs", params={"limit": 40})
                resp.raise_for_status()
                for item in resp.json().get("jobs", []):
                    title = item.get("title", "")
                    loc = item.get("candidate_required_location", "")
                    if loc and not any(k in loc.lower() for k in ("worldwide", "anywhere", "latam", "brazil", "brasil", "americas")):
                        continue
                    url = item.get("url", "")
                    out.append(
                        JobPosting(
                            external_id=f"remotive_{item.get('id')}",
                            source="remotive",
                            title=title,
                            company=item.get("company_name", "Não informada"),
                            location=f"Remoto ({loc or 'Worldwide'})",
                            url=url,
                            apply_url=url,
                            description=_html_to_text(item.get("description", ""))[:4000],
                            apply_channel=ApplyChannel.EXTERNAL_LINK,
                        )
                    )
        except Exception as exc:
            logger.warning("Remotive collection failed: %s", exc)
        return out

    def _collect_arbeitnow(self) -> list[JobPosting]:
        out: list[JobPosting] = []
        try:
            with httpx.Client(timeout=20.0) as client:
                resp = client.get("https://www.arbeitnow.com/api/job-board-api")
                resp.raise_for_status()
                for item in resp.json().get("data", [])[:40]:
                    if not item.get("remote"):
                        continue
                    url = item.get("url", "")
                    out.append(
                        JobPosting(
                            external_id=f"arbeitnow_{item.get('slug')}",
                            source="arbeitnow",
                            title=item.get("title", ""),
                            company=item.get("company_name", "Não informada"),
                            location="Remoto",
                            url=url,
                            apply_url=url,
                            description=_html_to_text(item.get("description", ""))[:4000],
                            apply_channel=ApplyChannel.EXTERNAL_LINK,
                        )
                    )
        except Exception as exc:
            logger.warning("Arbeitnow collection failed: %s", exc)
        return out

    def _collect_adzuna_br(self) -> list[JobPosting]:
        out: list[JobPosting] = []
        keywords = self.queries_cfg.get("public_api_keywords", [])[:6]
        with httpx.Client(timeout=20.0) as client:
            for kw in keywords:
                try:
                    resp = client.get(
                        "https://api.adzuna.com/v1/api/jobs/br/search/1",
                        params={
                            "app_id": self.settings.adzuna_app_id,
                            "app_key": self.settings.adzuna_app_key,
                            "what": kw,
                            "results_per_page": 15,
                            "max_days_old": 3,
                            "sort_by": "date",
                        },
                    )
                    resp.raise_for_status()
                    for item in resp.json().get("results", []):
                        url = item.get("redirect_url", "")
                        out.append(
                            JobPosting(
                                external_id=f"adzuna_{item.get('id')}",
                                source="adzuna_br",
                                title=item.get("title", ""),
                                company=(item.get("company") or {}).get("display_name", "Não informada"),
                                location=(item.get("location") or {}).get("display_name", "Brasil"),
                                url=url,
                                apply_url=url,
                                description=item.get("description", ""),
                                apply_channel=ApplyChannel.EXTERNAL_LINK,
                            )
                        )
                except Exception as exc:
                    logger.warning("Adzuna BR query '%s' failed: %s", kw, exc)
        return out

    def _collect_jooble(self) -> list[JobPosting]:
        out: list[JobPosting] = []
        keywords = self.queries_cfg.get("public_api_keywords", [])[:4]
        endpoints = [
            f"https://br.jooble.org/api/{self.settings.jooble_api_key}",
            f"https://jooble.org/api/{self.settings.jooble_api_key}",
        ]
        with httpx.Client(timeout=20.0) as client:
            for kw in keywords:
                resp = None
                for endpoint in endpoints:
                    try:
                        r = client.post(endpoint, json={"keywords": kw, "location": "Brasil"})
                        if r.status_code == 200:
                            resp = r
                            break
                    except Exception:
                        continue
                if resp is None:
                    logger.warning("Jooble query '%s' failed on br.jooble.org and jooble.org", kw)
                    continue
                for item in resp.json().get("jobs", [])[:15]:
                    url = item.get("link", "")
                    jid = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
                    out.append(
                        JobPosting(
                            external_id=f"jooble_{jid}",
                            source="jooble_br",
                            title=item.get("title", ""),
                            company=item.get("company", "Não informada"),
                            location=item.get("location", "Brasil"),
                            url=url,
                            apply_url=url,
                            description=_html_to_text(item.get("snippet", "")),
                            apply_channel=ApplyChannel.EXTERNAL_LINK,
                        )
                    )
        return out
