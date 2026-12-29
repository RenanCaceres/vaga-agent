from pathlib import Path
from unittest.mock import patch

import httpx

from vaga_agent.config import load_settings
from vaga_agent.search_client import SearchClient


ROOT = Path(__file__).resolve().parents[1]


def _make_settings():
    s = load_settings(ROOT)
    s.search_provider_order = "serper,tavily,serpapi,brave"
    s.serper_api_key = "fake_serper"
    s.tavily_api_key = "fake_tavily"
    s.serpapi_api_key = "fake_serpapi"
    s.brave_api_key = ""
    return s


def test_failover_serper_402_to_tavily_and_circuit_breaker():
    s = _make_settings()
    client = SearchClient(s, cooldown_seconds=3600)

    req = httpx.Request("POST", "https://google.serper.dev/search")
    err_402 = httpx.HTTPStatusError("Payment Required", request=req, response=httpx.Response(402, request=req))

    calls: list[str] = []

    def fake_call(provider: str, query: str, days: int, num: int):
        calls.append(provider)
        if provider == "serper":
            raise err_402
        if provider == "tavily":
            return [{"title": "Vaga IA", "link": "https://linkedin.com/posts/1", "snippet": "rh@ia.com"}]
        raise AssertionError("Should not reach serpapi when tavily succeeds")

    with patch.object(client, "_call_provider", side_effect=fake_call):
        items1, used1 = client.search("query 1")
        items2, used2 = client.search("query 2")

    assert used1 == "tavily"
    assert len(items1) == 1
    assert used2 == "tavily"
    # Second call skipped serper immediately because circuit breaker tripped on 402!
    assert calls == ["serper", "tavily", "tavily"]


def test_failover_cascades_all_the_way_to_serpapi():
    s = _make_settings()
    client = SearchClient(s, cooldown_seconds=3600)

    def fake_call(provider: str, query: str, days: int, num: int):
        if provider in ("serper", "tavily"):
            raise RuntimeError(f"{provider} down")
        if provider == "serpapi":
            return [{"title": "Estágio Gupy", "link": "https://acme.gupy.io/jobs/1", "snippet": "SQL"}]
        return []

    with patch.object(client, "_call_provider", side_effect=fake_call):
        items, used = client.search("query gupy")

    assert used == "serpapi"
    assert items[0]["link"] == "https://acme.gupy.io/jobs/1"
