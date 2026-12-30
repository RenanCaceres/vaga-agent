from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx

from .config import Settings

logger = logging.getLogger(__name__)


def _extract_json_block(text: str) -> dict[str, Any] | None:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fence.group(1) if fence else text
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        return json.loads(candidate[start : end + 1])
    except json.JSONDecodeError:
        return None


class LLMClient:
    """Unified async/sync client for Google Gemini and OpenAI-compatible APIs with graceful offline fallback."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._last_call_ts: float = 0.0
        self._cooldown_until: float = 0.0

    @property
    def is_available(self) -> bool:
        if time.monotonic() < self._cooldown_until:
            return False
        if self.settings.llm_provider == "gemini" and self.settings.gemini_api_key:
            return True
        if self.settings.llm_provider == "openai" and self.settings.openai_api_key:
            return True
        return False

    def complete_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        max_output_tokens: int = 1200,
    ) -> str | None:
        if not self.is_available:
            return None
        try:
            if self.settings.llm_provider == "gemini":
                return self._call_gemini(system_prompt, user_prompt, temperature, max_output_tokens=max_output_tokens)
            if self.settings.llm_provider == "openai":
                return self._call_openai(system_prompt, user_prompt, temperature)
        except Exception as exc:
            logger.warning("LLM call failed (%s), falling back to deterministic logic: %s", self.settings.llm_provider, exc)
        return None

    def complete_json(self, system_prompt: str, user_prompt: str, temperature: float = 0.1) -> dict[str, Any] | None:
        raw = self.complete_text(
            system_prompt + "\nRetorne EXCLUSIVAMENTE um objeto JSON válido, sem texto extra.",
            user_prompt,
            temperature=temperature,
        )
        if not raw:
            return None
        return _extract_json_block(raw)

    def _call_gemini(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_output_tokens: int = 1200,
    ) -> str:
        # Gentle pacing to stay within Gemini free-tier RPM limits
        elapsed = time.monotonic() - self._last_call_ts
        if elapsed < 1.5:
            time.sleep(1.5 - elapsed)
        self._last_call_ts = time.monotonic()

        fallback_chain: list[str] = []
        for m in (self.settings.gemini_model, "gemini-flash-lite-latest", "gemini-3.1-flash-lite"):
            if m and m not in fallback_chain:
                fallback_chain.append(m)

        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": temperature, "maxOutputTokens": max_output_tokens},
        }
        last_err: Exception | None = None
        got_rate_limit = False
        with httpx.Client(timeout=35.0) as client:
            for model_name in fallback_chain:
                url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model_name}:generateContent?key={self.settings.gemini_api_key}"
                )
                resp = client.post(url, json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    candidates = data.get("candidates") or []
                    if not candidates:
                        raise ValueError("Empty Gemini response")
                    parts = candidates[0].get("content", {}).get("parts", [])
                    return "".join(p.get("text", "") for p in parts).strip()
                if resp.status_code == 429:
                    got_rate_limit = True
                last_err = RuntimeError(f"Gemini {model_name} HTTP {resp.status_code}: {resp.text[:160]}")
                if resp.status_code not in (404, 429, 503):
                    raise last_err
        if got_rate_limit:
            self._cooldown_until = time.monotonic() + 60.0
            logger.info("Gemini hit HTTP 429 rate limit; pausing LLM calls for 60s (using deterministic fallback).")
        raise last_err or RuntimeError("All Gemini models failed")

    def _call_openai(self, system_prompt: str, user_prompt: str, temperature: float) -> str:
        url = f"{self.settings.openai_base_url.rstrip('/')}/chat/completions"
        headers = {"Authorization": f"Bearer {self.settings.openai_api_key}"}
        payload = {
            "model": self.settings.openai_model,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        with httpx.Client(timeout=35.0) as client:
            resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        return data["choices"][0]["message"]["content"].strip()
