from __future__ import annotations

import hashlib
import logging

from ..config import Settings
from ..models import ApplyChannel, JobPosting
from ..search_client import SearchClient
from .base import BaseCollector

logger = logging.getLogger(__name__)


def parse_gupy_search_item(title: str, snippet: str, url: str, track_hint: str = "backend") -> JobPosting:
    """Converts a public `site:gupy.io/jobs` search result into a structured JobPosting."""
    clean_title = title.replace(" - Gupy", "").replace(" | Gupy", "").strip()
    company = "Empresa (Gupy)"
    if "://" in url and ".gupy.io" in url.lower():
        host = url.split("://", 1)[1].split("/", 1)[0].lower()
        subdomain = host.replace(".gupy.io", "").strip()
        if subdomain and subdomain not in ("portal", "www"):
            company = subdomain.replace("-", " ").title()

    ext_id = "gupy_" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    return JobPosting(
        external_id=ext_id,
        source="gupy_search",
        title=clean_title[:120] or "Vaga na Gupy",
        company=company,
        location="Brasil / Conforme anúncio",
        url=url,
        apply_url=url,
        description=snippet,
        track_hint=track_hint,
        apply_channel=ApplyChannel.EXTERNAL_LINK,
    )


class GupySearchCollector(BaseCollector):
    """
    Discovers fresh public `site:gupy.io/jobs` opportunities with automatic failover
    (Serper -> Tavily -> SerpApi -> Brave).
    """

    name = "gupy_search"

    def __init__(self, settings: Settings, search_client: SearchClient | None = None) -> None:
        self.settings = settings
        self.queries_cfg = settings.load_search_queries()
        self.search_client = search_client or SearchClient(settings)

    def collect(self) -> list[JobPosting]:
        queries = self.queries_cfg.get("gupy_job_queries", [])
        if not queries:
            return []

        results: list[JobPosting] = []
        seen: set[str] = set()
        for entry in queries:
            q = entry["query"]
            track_hint = entry.get("track_hint", "backend")
            raw_items, provider_used = self.search_client.search(q, days=5, num=15)
            for item in raw_items:
                url = (item.get("link") or "").strip()
                if not url or url in seen or ".gupy.io/jobs/" not in url.lower():
                    continue
                seen.add(url)
                results.append(
                    parse_gupy_search_item(
                        title=item.get("title", ""),
                        snippet=item.get("snippet", ""),
                        url=url,
                        track_hint=track_hint,
                    )
                )
            logger.debug("Gupy query via '%s' returned %d items", provider_used, len(raw_items))
        logger.info("GupySearchCollector collected %d public Gupy jobs", len(results))
        return results
