"""Thin read-only client for the Hyperliquid public info API."""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any, Callable

log = logging.getLogger(__name__)

INFO_URL = "https://api.hyperliquid.xyz/info"
FILLS_PAGE_LIMIT = 2000  # userFillsByTime returns at most this many fills per response
MAX_FILL_PAGES = 10


class HyperliquidError(Exception):
    pass


def coin_dex(coin: str) -> str:
    """HIP-3 builder-dex assets look like 'xyz:AAPL'; main-dex assets have no prefix."""
    return coin.split(":", 1)[0] if ":" in coin else ""


def is_spot_coin(coin: str) -> bool:
    return "/" in coin or coin.startswith("@")


class HyperliquidClient:
    def __init__(
        self,
        wallet: str,
        *,
        url: str = INFO_URL,
        timeout: float = 15.0,
        retries: int = 3,
        transport: Callable[[dict], Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.wallet = wallet
        self.url = url
        self.timeout = timeout
        self.retries = retries
        self._transport = transport or self._http_post
        self._sleep = sleep

    # -- transport -------------------------------------------------------
    def _http_post(self, payload: dict) -> Any:
        req = urllib.request.Request(
            self.url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode())

    def _info(self, payload: dict) -> Any:
        last_exc: Exception | None = None
        for attempt in range(self.retries):
            try:
                return self._transport(payload)
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if exc.code not in (429, 500, 502, 503, 504):
                    break  # 4xx other than 429: retrying will not help
                delay = 5.0 * (attempt + 1) if exc.code == 429 else 1.0 * 2**attempt
            except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError, OSError) as exc:
                last_exc = exc
                delay = 1.0 * 2**attempt
            if attempt < self.retries - 1:
                log.warning("Hyperliquid %s: %s — повтор через %.0fс", payload.get("type"), last_exc, delay)
                self._sleep(delay)
        raise HyperliquidError(f"{payload.get('type')}: {last_exc}") from last_exc

    # -- queries ---------------------------------------------------------
    def open_orders(self) -> list[dict]:
        """All open orders incl. trigger orders (TP/SL), across the main dex and HIP-3 dexes."""
        data = self._info({"type": "frontendOpenOrders", "user": self.wallet, "dex": "ALL_DEXS"})
        if not isinstance(data, list):
            raise HyperliquidError(f"frontendOpenOrders: неожиданный ответ {str(data)[:200]}")
        flat: dict[int, dict] = {}

        def walk(order: dict) -> None:
            if order["oid"] not in flat:
                flat[order["oid"]] = order
            for child in order.get("children") or []:
                walk(child)

        for o in data:
            walk(o)
        return list(flat.values())

    def fills_since(self, start_ms: int) -> list[dict]:
        """Fills with time >= start_ms (all dexes + spot), oldest first, deduplicated by tid."""
        by_tid: dict[int, dict] = {}
        start = max(int(start_ms), 0)
        for _ in range(MAX_FILL_PAGES):
            page = self._info({"type": "userFillsByTime", "user": self.wallet, "startTime": start})
            if not isinstance(page, list):
                raise HyperliquidError(f"userFillsByTime: неожиданный ответ {str(page)[:200]}")
            for f in page:
                by_tid[f["tid"]] = f
            if len(page) < FILLS_PAGE_LIMIT:
                break
            next_start = max(f["time"] for f in page)
            if next_start <= start:
                break
            start = next_start
        return sorted(by_tid.values(), key=lambda f: (f["time"], f["tid"]))

    def clearinghouse_state(self, dex: str = "") -> dict:
        data = self._info({"type": "clearinghouseState", "user": self.wallet, "dex": dex})
        if not isinstance(data, dict):
            raise HyperliquidError(f"clearinghouseState: неожиданный ответ {str(data)[:200]}")
        return data

    def position(self, coin: str) -> dict | None:
        """Current position for a perp coin (leverage, liquidation price, ...) or None."""
        state = self.clearinghouse_state(coin_dex(coin))
        for ap in state.get("assetPositions", []):
            pos = ap.get("position", {})
            if pos.get("coin") == coin:
                return pos
        return None

    def _order_status(self, oid: int) -> dict:
        data = self._info({"type": "orderStatus", "user": self.wallet, "oid": oid})
        if not isinstance(data, dict):
            raise HyperliquidError(f"orderStatus: неожиданный ответ {str(data)[:200]}")
        return data

    def order_status(self, oid: int) -> tuple[str, int]:
        """(status, statusTimestamp) of an order, e.g. ('canceled', ms), ('filled', ms), ('open', ms).

        Orders the exchange does not know about come back as ('unknownOid', 0).
        """
        data = self._order_status(oid)
        if data.get("status") != "order":
            return str(data.get("status", "unknown")), 0
        inner = data["order"]
        return str(inner["status"]), int(inner.get("statusTimestamp", 0))

    def order(self, oid: int) -> dict | None:
        """The order itself (type, reduce-only, trigger condition, ...) whatever its status, or None."""
        data = self._order_status(oid)
        if data.get("status") != "order":
            return None
        return data["order"].get("order")
