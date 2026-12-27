from __future__ import annotations

import httpx

from .errors import UpstreamError


class RealTelegram:
    """Minimal Telegram Bot API sender. The bot only sends messages."""

    def __init__(self, bot_token: str, chat_id: str):
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._http = httpx.Client(
            timeout=httpx.Timeout(connect=10.0, read=20.0, write=20.0, pool=10.0),
            follow_redirects=False,
            trust_env=False,
        )

    def close(self) -> None:
        self._http.close()

    def send(self, text: str) -> None:
        # The bot token is part of the URL. Never include the URL, request
        # headers, or response bodies in raised errors or logs.
        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        try:
            response = self._http.post(
                url,
                data={
                    "chat_id": self._chat_id,
                    "text": text,
                    "disable_web_page_preview": "true",
                },
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(
                "transient", "Could not reach Telegram"
            ) from exc
        if response.status_code == 429:
            retry_after: float | None = None
            try:
                value = response.json().get("parameters", {}).get("retry_after")
                if isinstance(value, (int, float)) and value > 0:
                    retry_after = float(value)
            except (ValueError, AttributeError, TypeError):
                pass
            raise UpstreamError(
                "transient", "Telegram rate-limited notifications", retry_after=retry_after
            )
        if response.status_code >= 500:
            raise UpstreamError("transient", "Telegram is temporarily unavailable")
        if response.status_code != 200:
            raise UpstreamError(
                "permanent",
                f"Telegram rejected the notification (HTTP {response.status_code})",
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise UpstreamError(
                "transient", "Telegram returned an unreadable response"
            ) from exc
        if payload.get("ok") is not True:
            raise UpstreamError("permanent", "Telegram rejected the notification")
