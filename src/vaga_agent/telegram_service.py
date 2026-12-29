from __future__ import annotations

import logging

import httpx

from .config import Settings

logger = logging.getLogger(__name__)


class TelegramService:
    """Optional Telegram notifier for real-time alerts (PJ review, CAPTCHA pause, new Q&A, daily summary)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def is_configured(self) -> bool:
        return bool(self.settings.telegram_bot_token and self.settings.telegram_chat_id)

    def send_text(self, text: str) -> bool:
        if not self.is_configured:
            return False
        url = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/sendMessage"
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(
                    url,
                    json={
                        "chat_id": self.settings.telegram_chat_id,
                        "text": text[:4000],
                        "disable_web_page_preview": True,
                    },
                )
                if resp.status_code != 200:
                    logger.warning("Telegram send_text failed (HTTP %d): %s", resp.status_code, resp.text[:200])
                    return False
            return True
        except Exception as exc:
            logger.warning("Telegram send_text failed: %s", exc)
            return False
