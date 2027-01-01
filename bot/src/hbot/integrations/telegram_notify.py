from __future__ import annotations

import logging
import re

import httpx

from hbot.config import Settings

logger = logging.getLogger(__name__)


class TelegramNotifier:
    """Sends concise Thai alerts to Telegram. Clean no-op when unconfigured."""

    def __init__(self, settings: Settings):
        self.token = settings.telegram_bot_token
        self.chat_id = settings.telegram_chat_id

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def send(self, text: str) -> bool:
        if not self.enabled:
            logger.info("[TG-DRY] %s", text.replace("\n", " | "))
            return False
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        try:
            with httpx.Client(timeout=8.0) as client:
                resp = client.post(
                    url,
                    json={
                        "chat_id": self.chat_id,
                        "text": text,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    },
                )
                if resp.status_code == 400:
                    plain = re.sub(
                        r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|a|tg-spoiler|blockquote)(?:\s[^>]*)?>",
                        "",
                        text,
                        flags=re.IGNORECASE,
                    )
                    resp = client.post(
                        url,
                        json={
                            "chat_id": self.chat_id,
                            "text": plain,
                            "disable_web_page_preview": True,
                        },
                    )
                resp.raise_for_status()
            return True
        except Exception as exc:
            logger.warning("Telegram send failed: %s", exc)
            return False
