"""One polling cycle: find new fills, new open orders and vanished orders, notify, remember what was reported."""
from __future__ import annotations

import json
import logging
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import tzinfo
from pathlib import Path
from typing import Callable, Protocol

from . import formatting
from .hyperliquid import HyperliquidClient, HyperliquidError, is_spot_coin
from .telegram import TelegramError
from .trades import TradeGroup, group_fills

log = logging.getLogger(__name__)

# Fills are re-requested from (last successful poll - OVERLAP) and de-duplicated by trade id,
# so a fill that the API indexes late is not lost.
OVERLAP_MS = 10 * 60 * 1000
ORDER_RETENTION_MS = 7 * 24 * 3600 * 1000  # forget closed orders' ids after a week (oids are never reused)
SILENT_ENDINGS = {"filled", "triggered"}  # an executed order is reported through its fill, not here
MAX_UNRESOLVED_CHECKS = 5  # polls to wait for orderStatus to settle before giving up on a vanished order


class Notifier(Protocol):
    def send(self, text: str) -> None: ...


@dataclass
class State:
    initialized: bool = False
    last_poll_ms: int = 0
    seen_fills: dict[str, int] = field(default_factory=dict)  # tid -> fill time
    announced_orders: dict[str, int] = field(default_factory=dict)  # oid -> first seen time
    # orders currently resting on the book: oid -> {"o": order snapshot, "cls": class key, "miss": int}
    open_orders: dict[str, dict] = field(default_factory=dict)


class StateStore:
    """JSON file with an atomic write. path=None keeps everything in memory."""

    def __init__(self, path: Path | None) -> None:
        self.path = path

    def load(self) -> State:
        if self.path is None or not self.path.exists():
            return State()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return State(
                initialized=bool(raw["initialized"]),
                last_poll_ms=int(raw["last_poll_ms"]),
                seen_fills={str(k): int(v) for k, v in raw["seen_fills"].items()},
                announced_orders={str(k): int(v) for k, v in raw["announced_orders"].items()},
                # absent in state files written by older versions: filled in silently on the next poll
                open_orders={str(k): dict(v) for k, v in raw.get("open_orders", {}).items()},
            )
        except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
            log.warning("Файл состояния %s повреждён (%s) — начинаю заново без уведомлений о прошлом", self.path, exc)
            return State()

    def save(self, state: State) -> None:
        if self.path is None:
            return
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(state.__dict__), encoding="utf-8")
        os.replace(tmp, self.path)


@dataclass
class _Event:
    ts: int
    priority: int  # fills before orders when timestamps are equal
    render: Callable[[], str]
    commit: Callable[[State], None]


class Monitor:
    def __init__(
        self,
        hl: HyperliquidClient,
        notifier: Notifier,
        store: StateStore,
        tz: tzinfo,
        *,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        self.hl = hl
        self.notifier = notifier
        self.store = store
        self.tz = tz
        self._now_ms = now_ms
        self.state = store.load()

    # -- public ------------------------------------------------------------
    def poll_once(self) -> int:
        """Run one cycle. Returns the number of notifications sent. Raises HyperliquidError on API failure."""
        state = self.state
        started = self._now_ms()
        window_start = (state.last_poll_ms if state.initialized else started) - OVERLAP_MS
        orders = self.hl.open_orders()
        fills = self.hl.fills_since(window_start)

        if not state.initialized:
            self._baseline(started, orders, fills)
            return 0

        events = self._collect(orders, fills)
        sent, complete = self._deliver(events)
        if complete:
            state.last_poll_ms = started
        self._prune(orders)
        self.store.save(state)
        return sent

    # -- internals -----------------------------------------------------------
    def _baseline(self, started: int, orders: list[dict], fills: list[dict]) -> None:
        s = self.state
        s.seen_fills = {str(f["tid"]): f["time"] for f in fills}
        s.announced_orders = {str(o["oid"]): started for o in orders}
        s.open_orders = {str(o["oid"]): self._tracked(o, formatting.order_class(o)) for o in orders}
        s.last_poll_ms = started
        s.initialized = True
        self.store.save(s)
        log.info("Первый запуск: запомнил %d ордеров и %d свежих сделок, уведомления — только о новом", len(orders), len(fills))

    @staticmethod
    def _tracked(order: dict, cls: str) -> dict:
        return {"o": order, "cls": cls, "miss": 0}

    def _collect(self, orders: list[dict], fills: list[dict]) -> list[_Event]:
        s = self.state
        events: list[_Event] = []

        # --- fills -> trades ---
        new_fills = [f for f in fills if str(f["tid"]) not in s.seen_fills]
        tid_time = {f["tid"]: f["time"] for f in new_fills}
        for g in group_fills(new_fills):
            def commit(st: State, g: TradeGroup = g) -> None:
                for tid in g.tids:
                    st.seen_fills[str(tid)] = tid_time[tid]

            if not g.notify:
                commit(s)  # e.g. spot dust conversion: remember, don't report
                continue
            events.append(_Event(g.time, 0, lambda g=g: self._render_trade(g), commit))

        # --- open orders ---
        current = {str(o["oid"]): o for o in orders}
        for oid, o in current.items():
            if oid not in s.announced_orders:
                holder: dict = {}
                events.append(
                    _Event(
                        o.get("timestamp", 0),
                        1,
                        lambda o=o, h=holder: self._render_order(o, h),
                        lambda st, oid=oid, o=o, h=holder: self._commit_order(st, oid, o, h),
                    )
                )
            elif oid not in s.open_orders:  # known but untracked (state from an older version): track quietly
                s.open_orders[oid] = self._tracked(o, formatting.order_class(o))
            else:  # still resting: keep the freshest snapshot (remaining size changes on partial fills)
                s.open_orders[oid].update(o=o, miss=0)

        # --- orders that vanished from the book: cancelled? ---
        events.extend(self._cancellation_events(current))

        events.sort(key=lambda e: (e.ts, e.priority))
        return events

    def _render_trade(self, g: TradeGroup) -> str:
        pos = None
        if not g.spot and g.kind in ("open", "increase", "flip"):
            try:
                pos = self.hl.position(g.coin)
            except HyperliquidError as exc:  # context is nice-to-have, the notification is not
                log.warning("Не удалось получить плечо/ликвидацию для %s: %s", g.coin, exc)
        return formatting.format_trade(g, pos, self.tz)

    def _render_order(self, o: dict, holder: dict) -> str:
        pos = None
        if formatting.needs_position_context(o) and not is_spot_coin(o["coin"]):
            try:  # a reduce-only limit on the profit side of the entry price is a take-profit
                pos = self.hl.position(o["coin"])
            except HyperliquidError as exc:
                log.warning("Не удалось получить позицию для %s: %s", o["coin"], exc)
        holder["cls"] = formatting.order_class(o, pos)
        return formatting.format_order(o, self.tz, holder["cls"])

    def _commit_order(self, st: State, oid: str, o: dict, holder: dict) -> None:
        st.announced_orders[oid] = self._now_ms()
        st.open_orders[oid] = self._tracked(o, holder.get("cls") or formatting.order_class(o))

    def _cancellation_events(self, current: dict[str, dict]) -> list[_Event]:
        s = self.state
        by_group: dict[tuple[str, str], list[tuple[str, dict, str, int]]] = defaultdict(list)
        for oid in [k for k in s.open_orders if k not in current]:
            tracked = s.open_orders[oid]
            try:
                status, ts = self.hl.order_status(int(oid))
            except HyperliquidError as exc:
                log.warning("Не удалось узнать статус ордера %s: %s (повторю в следующем цикле)", oid, exc)
                continue
            if status in SILENT_ENDINGS:
                del s.open_orders[oid]
            elif "cancel" in status.lower() or "reject" in status.lower():
                by_group[(tracked["o"]["coin"], status)].append((oid, tracked["o"], tracked["cls"], ts or self._now_ms()))
            else:  # 'open' / 'unknownOid': the order index may lag behind the book for a moment
                tracked["miss"] += 1
                if tracked["miss"] >= MAX_UNRESOLVED_CHECKS:
                    log.warning("Ордер %s пропал из списка, а статус так и не определился (%s) — перестаю следить", oid, status)
                    del s.open_orders[oid]

        events = []
        for (_coin, status), rows in by_group.items():
            oids = [r[0] for r in rows]
            items = [(r[1], r[2]) for r in rows]
            ts = min(r[3] for r in rows)

            def commit(st: State, oids: list[str] = oids) -> None:
                for oid in oids:
                    st.open_orders.pop(oid, None)

            events.append(
                _Event(ts, 2, lambda items=items, status=status, ts=ts: formatting.format_cancellations(items, status, ts, self.tz), commit)
            )
        return events

    def _deliver(self, events: list[_Event]) -> tuple[int, bool]:
        sent = 0
        for ev in events:
            try:
                self.notifier.send(ev.render())
            except TelegramError as exc:
                # keep chronological order: stop here, everything unsent is retried on the next poll
                log.error("Не отправлено в Telegram: %s (осталось %d событий, повторю в следующем цикле)", exc, len(events) - sent)
                return sent, False
            ev.commit(self.state)
            self.store.save(self.state)
            sent += 1
        return sent, True

    def _prune(self, open_orders: list[dict]) -> None:
        s = self.state
        fill_cutoff = s.last_poll_ms - 2 * OVERLAP_MS
        s.seen_fills = {k: t for k, t in s.seen_fills.items() if t >= fill_cutoff}
        still_open = {str(o["oid"]) for o in open_orders}
        order_cutoff = self._now_ms() - ORDER_RETENTION_MS
        s.announced_orders = {
            k: t for k, t in s.announced_orders.items() if k in still_open or k in s.open_orders or t >= order_cutoff
        }
