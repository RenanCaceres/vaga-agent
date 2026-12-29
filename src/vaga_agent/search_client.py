from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from .config import Settings

logger = logging.getLogger(__name__)

# Status codes that indicate exhausted quota, invalid key, or rate limit -> trip circuit breaker
TRIP_STATUS_CODES = {400, 401, 402, 403, 429}


class SearchClient:
    """
    Resilient multi-provider search client with automatic cascading failover + circuit breaker.
    Default order: Serper (Plan A) -> Tavily (Plan B) -> SerpApi (Plan C) -> Brave (Plan D).
    If a provider runs out of credits (HTTP 402/403/429) or fails, the client seamlessly
    switches to the next configured provider and cools down the failing one.
    """

    def __init__(self, settings: Settings, cooldown_seconds: int = 3600) -> None:
        self.settings = settings
        self.cooldown_seconds = cooldown_seconds
        self._disabled_until: dict[str, float] = {}

    def configured_providers(self) -> list[str]:
        order = [p.strip().lower() for p in self.settings.search_provider_order.split(",") if p.strip()]
        available: list[str] = []
        for name in order:
            if name == "serper" and self.settings.serper_api_key:
                available.append("serper")
            elif name == "tavily" and self.settings.tavily_api_key:
                available.append("tavily")
            elif name == "serpapi" and self.settings.serpapi_api_key:
                available.append("serpapi")
            elif name == "brave" and self.settings.brave_api_key:
                available.append("brave")
        return available

    def search(self, query: str, days: int = 1, num: int = 15) -> tuple[list[dict[str, str]], str]:
        """
        Executes a web search trying each configured provider in priority order.
        Returns (normalized_results, provider_used). Each result has keys: title, link, snippet.
        """
        providers = self.configured_providers()
        if not providers:
            logger.debug("No search provider configured (SERPER/TAVILY/SERPAPI/BRAVE)")
            return [], "none"

        now = time.monotonic()
        for provider in providers:
            disabled_until = self._disabled_until.get(provider, 0.0)
            if now < disabled_until:
                logger.debug("Skipping provider '%s' (cooldown active for %.0fs)", provider, disabled_until - now)
                continue

            try:
                items = self._call_provider(provider, query, days=days, num=num)
                return items, provider
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                if code in TRIP_STATUS_CODES:
                    self._disabled_until[provider] = now + self.cooldown_seconds
                    logger.warning(
                        "Search provider '%s' returned HTTP %d (quota/auth/limit) — switching to next backup for %ds!",
                        provider,
                        code,
                        self.cooldown_seconds,
                    )
                else:
                    logger.warning("Search provider '%s' HTTP error %d; trying backup provider...", provider, code)
            except Exception as exc:
                logger.warning("Search provider '%s' failed (%s); trying backup provider...", provider, exc)

        logger.error("All configured search providers failed for query: %s", query[:80])
        return [], "exhausted"

    def _call_provider(self, provider: str, query: str, days: int, num: int) -> list[dict[str, str]]:
        if provider == "serper":
            return self._search_serper(query, days=days, num=num)
        if provider == "tavily":
            return self._search_tavily(query, days=days, num=num)
        if provider == "serpapi":
            return self._search_serpapi(query, days=days, num=num)
        if provider == "brave":
            return self._search_brave(query, days=days, num=num)
        raise ValueError(f"Unknown provider: {provider}")

    def _search_serper(self, query: str, days: int, num: int) -> list[dict[str, str]]:
        tbs = "qdr:d" if days <= 1 else "qdr:w"
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": self.settings.serper_api_key, "Content-Type": "application/json"},
                json={"q": query, "gl": "br", "hl": "pt-br", "num": num, "tbs": tbs},
            )
            resp.raise_for_status()
            raw = resp.json().get("organic", [])
        return [
            {
                "title": str(item.get("title") or ""),
                "link": str(item.get("link") or ""),
                "snippet": str(item.get("snippet") or ""),
            }
            for item in raw
            if item.get("link")
        ]

    def _search_tavily(self, query: str, days: int, num: int) -> list[dict[str, str]]:
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": self.settings.tavily_api_key,
                    "query": query,
                    "search_depth": "basic",
                    "max_results": min(num, 15),
                    "days": max(1, days),
                },
            )
            resp.raise_for_status()
            raw = resp.json().get("results", [])
        return [
            {
                "title": str(item.get("title") or ""),
                "link": str(item.get("url") or ""),
                "snippet": str(item.get("content") or ""),
            }
            for item in raw
            if item.get("url")
        ]

    def _search_serpapi(self, query: str, days: int, num: int) -> list[dict[str, str]]:
        tbs = "qdr:d" if days <= 1 else "qdr:w"
        with httpx.Client(timeout=25.0) as client:
            resp = client.get(
                "https://serpapi.com/search.json",
                params={
                    "engine": "google",
                    "q": query,
                    "gl": "br",
                    "hl": "pt",
                    "num": min(num, 15),
                    "tbs": tbs,
                    "api_key": self.settings.serpapi_api_key,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("error"):
                raise RuntimeError(f"SerpApi error: {data['error']}")
            raw = data.get("organic_results", [])
        return [
            {
                "title": str(item.get("title") or ""),
                "link": str(item.get("link") or ""),
                "snippet": str(item.get("snippet") or ""),
            }
            for item in raw
            if item.get("link")
        ]

    def _search_brave(self, query: str, days: int, num: int) -> list[dict[str, str]]:
        freshness = "pd" if days <= 1 else "pw"
        with httpx.Client(timeout=20.0) as client:
            resp = client.get(
                "https://api.search.brave.com/res/v1/web/search",
                headers={
                    "Accept": "application/json",
                    "X-Subscription-Token": self.settings.brave_api_key,
                },
                params={
                    "q": query,
                    "country": "BR",
                    "search_lang": "pt-br",
                    "count": min(num, 20),
                    "freshness": freshness,
                },
            )
            resp.raise_for_status()
            raw = (resp.json().get("web") or {}).get("results", [])
        return [
            {
                "title": str(item.get("title") or ""),
                "link": str(item.get("url") or ""),
                "snippet": str(item.get("description") or ""),
            }
            for item in raw
            if item.get("url")
        ]
