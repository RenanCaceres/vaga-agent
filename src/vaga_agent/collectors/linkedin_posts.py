from __future__ import annotations

import hashlib
import logging
import re

from ..config import Settings
from ..matcher import (
    extract_external_apply_urls,
    extract_recruiter_emails,
    extract_requested_subject,
)
from ..models import ApplyChannel, JobPosting
from ..search_client import SearchClient
from .base import BaseCollector

logger = logging.getLogger(__name__)

LINKEDIN_HIRING_INTENT_RE = re.compile(
    r"\b(vaga[s]?|est[aá]gio|estagi[aá]ri[oa]|oportunidade[s]?|contratando|contrata-se|"
    r"estamos\s+buscando|buscamos|processo\s+seletivo|envie\s+seu\s+curr[ií]culo|"
    r"enviar\s+(?:o\s+)?(?:curr[ií]culo|cv)|candidat(?:e-se|ar-se)|hiring|we're\s+hiring|we\s+are\s+hiring)\b",
    re.IGNORECASE,
)


def parse_linkedin_post_item(
    title: str,
    snippet: str,
    url: str,
    track_hint: str = "backend",
) -> JobPosting:
    """
    Converts a public LinkedIn post search result into a structured JobPosting,
    automatically identifying recruiter email addresses, requested subjects, and external apply links.
    """
    combined = f"{title}\n{snippet}"
    emails = extract_recruiter_emails(combined)
    ext_urls = extract_external_apply_urls(combined, source_url=url)
    requested_subject = extract_requested_subject(combined)

    recruiter_email = emails[0] if emails else ""
    apply_url = ext_urls[0] if ext_urls else url

    if recruiter_email and ext_urls:
        channel = ApplyChannel.BOTH
    elif recruiter_email:
        channel = ApplyChannel.EMAIL
    else:
        channel = ApplyChannel.EXTERNAL_LINK

    recruiter_name = ""
    if " no linkedin" in title.lower():
        recruiter_name = title.split(" no LinkedIn", 1)[0].split(" no linkedin", 1)[0].strip(" -|:")
    elif " on linkedin" in title.lower():
        recruiter_name = title.split(" on LinkedIn", 1)[0].split(" on linkedin", 1)[0].strip(" -|:")

    clean_title = title.replace(" | LinkedIn", "").strip()
    if len(clean_title) > 120:
        clean_title = clean_title[:117] + "..."

    ext_id = "li_post_" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    return JobPosting(
        external_id=ext_id,
        source="linkedin_posts",
        title=clean_title or "Post de Recrutador no LinkedIn",
        company=f"Post LinkedIn ({recruiter_name})" if recruiter_name else "Recrutador LinkedIn",
        location="",
        url=url,
        apply_url=apply_url,
        recruiter_email=recruiter_email,
        recruiter_name=recruiter_name,
        requested_email_subject=requested_subject,
        description=snippet,
        track_hint=track_hint,
        apply_channel=channel,
    )


class LinkedInPostsCollector(BaseCollector):
    """
    Safe 24/7 LinkedIn recruiter post collector with automatic failover (Serper -> Tavily -> SerpApi -> Brave).
    Queries public search indexes for `site:linkedin.com/posts` published in the last 24 hours —
    NEVER logs into or scrapes your LinkedIn account directly.
    """

    name = "linkedin_posts"

    def __init__(self, settings: Settings, search_client: SearchClient | None = None) -> None:
        self.settings = settings
        self.queries_cfg = settings.load_search_queries()
        self.search_client = search_client or SearchClient(settings)

    def collect(self) -> list[JobPosting]:
        queries = self.queries_cfg.get("linkedin_post_queries", [])
        if not queries:
            return []

        results: list[JobPosting] = []
        seen_urls: set[str] = set()

        for entry in queries:
            q = entry["query"]
            track_hint = entry.get("track_hint", "backend")
            raw_items, provider_used = self.search_client.search(q, days=1, num=15)
            for item in raw_items:
                url = (item.get("link") or "").strip()
                if not url or url in seen_urls or "linkedin.com" not in url.lower():
                    continue
                combined = f"{item.get('title', '')}\n{item.get('snippet', '')}"
                if not LINKEDIN_HIRING_INTENT_RE.search(combined):
                    continue
                seen_urls.add(url)
                results.append(
                    parse_linkedin_post_item(
                        title=item.get("title", ""),
                        snippet=item.get("snippet", ""),
                        url=url,
                        track_hint=track_hint,
                    )
                )
            logger.debug("LinkedIn query via '%s' returned %d items", provider_used, len(raw_items))

        logger.info("LinkedInPostsCollector collected %d public recruiter posts", len(results))
        return results
