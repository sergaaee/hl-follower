"""Minimal Telegram Bot API client (sendMessage into a group, optionally into a topic/thread)."""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any, Callable

log = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"
MAX_RETRY_AFTER = 120


class TelegramError(Exception):
    pass


class TelegramNotifier:
    def __init__(
        self,
        token: str,
        chat_id: str,
        thread_id: int | None = None,
        *,
        api_base: str = API_BASE,
        timeout: float = 15.0,
        retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._endpoint = f"{api_base}/bot{token}"  # contains the secret: never log it
        self.chat_id = chat_id
        self.thread_id = thread_id
        self.timeout = timeout
        self.retries = retries
        self._sleep = sleep

    def build_payload(self, text: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if self.thread_id is not None:
            payload["message_thread_id"] = self.thread_id
        return payload

    def send(self, text: str) -> None:
        self._call("sendMessage", self.build_payload(text))

    def check(self) -> str:
        """Quietly verify token and chat access (posts nothing). Returns the chat title."""
        chat = self._call("getChat", {"chat_id": self.chat_id})
        return str(chat.get("title") or chat.get("username") or chat.get("id"))

    def _call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        data = json.dumps(payload).encode()
        last_error = "unknown error"
        for attempt in range(self.retries):
            req = urllib.request.Request(
                f"{self._endpoint}/{method}", data=data, headers={"Content-Type": "application/json"}, method="POST"
            )
            delay = 1.0 * 2**attempt
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = json.loads(resp.read().decode())
                if body.get("ok"):
                    result = body.get("result")
                    return result if isinstance(result, dict) else {}
                raise TelegramError(f"{method}: {body.get('description')}")
            except urllib.error.HTTPError as exc:
                body = _read_json(exc)
                last_error = f"HTTP {exc.code}: {body.get('description', exc.reason)}"
                if exc.code == 429:
                    delay = min(float(body.get("parameters", {}).get("retry_after", 5)) + 1, MAX_RETRY_AFTER)
                elif exc.code < 500:
                    # 400 (bad chat/thread id), 401 (bad token), 403 (bot kicked) — retrying is pointless
                    raise TelegramError(f"{method}: {last_error}") from None
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, json.JSONDecodeError) as exc:
                last_error = str(exc) or type(exc).__name__
            if attempt < self.retries - 1:
                log.warning("Telegram: %s — повтор через %.0fс", last_error, delay)
                self._sleep(delay)
        raise TelegramError(f"{method}: {last_error}")


def _read_json(exc: urllib.error.HTTPError) -> dict:
    try:
        data = json.loads(exc.read().decode())
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - best effort error body parsing
        return {}


class ConsoleNotifier:
    """Used with --dry-run / --replay: prints messages instead of sending them."""

    def send(self, text: str) -> None:
        import html
        import re

        print(html.unescape(re.sub(r"</?[a-z]+>", "", text)))
        print("-" * 40, flush=True)

    def check(self) -> str:
        return "console"
