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
from .trades import TradeGroup, close_origin, group_fills

log = logging.getLogger(__name__)

# Fills are re-requested from (last successful poll - OVERLAP) and de-duplicated by trade id,
# so a fill that the API indexes late is not lost.
OVERLAP_MS = 10 * 60 * 1000
ORDER_RETENTION_MS = 7 * 24 * 3600 * 1000  # forget closed orders' ids after a week (oids are never reused)
STARTING_KINDS = {"open", "flip"}  # trades that start a fresh position, which will want a stop/take
SILENT_ENDINGS = {"filled", "triggered"}  # an executed order is reported through its fill, not here
# A stop/take counts as "placed with the position" when it was placed from a few seconds before the fill up to
# this long after it (so a stop set hours later, e.g. while catching up after downtime, is never merged in).
ORDER_BEFORE_FILL_SLACK_MS = 5_000
ATTACH_WINDOW_MS = 2 * 60_000
MOVE_WINDOW_MS = 15_000  # cancel + new stop/take on the same coin and side this close in time = the order was moved
MOVABLE_CLASSES = {"sl", "tp"}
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
class _Gone:
    """A tracked order that left the book and did not execute (cancelled / rejected)."""

    oid: str
    o: dict
    cls: str
    status: str
    ts: int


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
        settle_seconds: float = 10.0,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.hl = hl
        self.notifier = notifier
        self.store = store
        self.tz = tz
        self.settle_seconds = settle_seconds
        self._now_ms = now_ms
        self._sleep = sleep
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

        if self.settle_seconds > 0 and self._starts_new_position(fills):
            # A new position usually gets its stop/take within seconds: wait a little, then look again so they
            # go out in ONE message with the position instead of one message each.
            self._sleep(self.settle_seconds)
            try:
                orders, fills = self.hl.open_orders(), self.hl.fills_since(window_start)
            except HyperliquidError as exc:
                log.warning("Не удалось обновить данные после паузы (%s) — отправляю то, что есть", exc)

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

    def _starts_new_position(self, fills: list[dict]) -> bool:
        unseen = [f for f in fills if str(f["tid"]) not in self.state.seen_fills]
        return any(g.notify and g.kind in STARTING_KINDS for g in group_fills(unseen))

    def _collect(self, orders: list[dict], fills: list[dict]) -> list[_Event]:
        s = self.state
        events: list[_Event] = []

        current = {str(o["oid"]): o for o in orders}
        new_orders = {oid: o for oid, o in current.items() if oid not in s.announced_orders}
        claimed: set[str] = set()  # new orders reported inside a "new position" message

        # --- fills -> trades ---
        new_fills = [f for f in fills if str(f["tid"]) not in s.seen_fills]
        tid_time = {f["tid"]: f["time"] for f in new_fills}
        for g in group_fills(new_fills):
            attached: list[dict] = []
            if g.notify and g.kind in STARTING_KINDS:
                attached = [
                    o
                    for oid, o in new_orders.items()
                    if oid not in claimed
                    and o["coin"] == g.coin
                    and (formatting.is_trigger_order(o) or o.get("reduceOnly"))
                    and g.time - ORDER_BEFORE_FILL_SLACK_MS <= o.get("timestamp", 0) <= g.time + ATTACH_WINDOW_MS
                ]
                claimed.update(str(o["oid"]) for o in attached)
            holder: dict = {}

            def commit(st: State, g: TradeGroup = g, attached: list[dict] = attached, holder: dict = holder) -> None:
                for tid in g.tids:
                    st.seen_fills[str(tid)] = tid_time[tid]
                for o in attached:
                    self._commit_order(st, str(o["oid"]), o, {"cls": holder.get("cls", {}).get(str(o["oid"]))})

            if not g.notify:
                commit(s)  # e.g. spot dust conversion: remember, don't report
                continue
            events.append(_Event(g.time, 0, lambda g=g, a=attached, h=holder: self._render_trade(g, a, h), commit))

        # --- orders that vanished from the book: cancelled? a stop/take cancelled and re-placed = moved ---
        gone = self._vanished(current)
        moves = self._pair_moves({k: o for k, o in new_orders.items() if k not in claimed}, gone)
        moved_new = {str(n["oid"]) for n, _ in moves}
        for new, old in moves:
            events.append(
                _Event(
                    new.get("timestamp", 0),
                    1,
                    lambda new=new, old=old: self._render_move(old, new),
                    lambda st, new=new, old=old: self._commit_move(st, old, new),
                )
            )

        # --- open orders ---
        for oid, o in current.items():
            if oid in claimed or oid in moved_new:
                continue
            if oid not in s.announced_orders:
                holder = {}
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

        events.extend(self._cancellation_events([g for g in gone if g.oid not in {m[1].oid for m in moves}]))

        events.sort(key=lambda e: (e.ts, e.priority))
        return events

    def _render_trade(self, g: TradeGroup, attached: list[dict], holder: dict) -> str:
        pos = None
        if not g.spot and g.kind in ("open", "increase", "flip"):
            try:
                pos = self.hl.position(g.coin)
            except HyperliquidError as exc:  # context is nice-to-have, the notification is not
                log.warning("Не удалось получить плечо/ликвидацию для %s: %s", g.coin, exc)

        protective = [(o, formatting.order_class(o, pos)) for o in attached]
        holder["cls"] = {str(o["oid"]): cls for o, cls in protective}
        return formatting.format_trade(g, pos, self.tz, origin=self._close_origin(g), protective=protective)

    def _close_origin(self, g: TradeGroup) -> str | None:
        """Take-profit, stop-loss or the trader's own order? Needs the order behind the fill."""
        if g.spot or g.oid is None or g.kind not in ("reduce", "close", "flip") or g.liquidation:
            return None
        try:
            order = self.hl.order(g.oid)
        except HyperliquidError as exc:
            log.warning("Не удалось определить, чем закрыта позиция %s: %s", g.coin, exc)
            return None
        return close_origin(order, g) if order else None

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

    def _vanished(self, current: dict[str, dict]) -> list[_Gone]:
        """Ask the exchange what happened to tracked orders that are no longer on the book."""
        s = self.state
        gone: list[_Gone] = []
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
                gone.append(_Gone(oid, tracked["o"], tracked["cls"], status, ts or self._now_ms()))
            else:  # 'open' / 'unknownOid': the order index may lag behind the book for a moment
                tracked["miss"] += 1
                if tracked["miss"] >= MAX_UNRESOLVED_CHECKS:
                    log.warning("Ордер %s пропал из списка, а статус так и не определился (%s) — перестаю следить", oid, status)
                    del s.open_orders[oid]
        return gone

    @staticmethod
    def _pair_moves(new_orders: dict[str, dict], gone: list[_Gone]) -> list[tuple[dict, _Gone]]:
        """(new order, cancelled order) pairs that are really one stop/take being moved."""
        pairs: list[tuple[dict, _Gone]] = []
        used: set[str] = set()
        for new in sorted(new_orders.values(), key=lambda o: o.get("timestamp", 0)):
            cls = formatting.order_class(new)
            if cls not in MOVABLE_CLASSES:
                continue
            candidates = [
                (abs(new.get("timestamp", 0) - g.ts), g)
                for g in gone
                if g.oid not in used
                and g.status == "canceled"  # cancelled by the trader, not by the exchange
                and g.cls == cls
                and g.o["coin"] == new["coin"]
                and g.o["side"] == new["side"]
                and abs(new.get("timestamp", 0) - g.ts) <= MOVE_WINDOW_MS
            ]
            if candidates:
                old = min(candidates, key=lambda c: c[0])[1]
                used.add(old.oid)
                pairs.append((new, old))
        return pairs

    def _render_move(self, old: _Gone, new: dict) -> str:
        pos = None
        if old.cls == "sl":  # the entry price tells a move to break-even from an ordinary move
            try:
                pos = self.hl.position(new["coin"])
            except HyperliquidError as exc:
                log.warning("Не удалось получить позицию для %s: %s", new["coin"], exc)
        return formatting.format_order_moved(old.o, new, old.cls, pos, self.tz)

    def _commit_move(self, st: State, old: _Gone, new: dict) -> None:
        st.open_orders.pop(old.oid, None)
        self._commit_order(st, str(new["oid"]), new, {"cls": old.cls})

    def _cancellation_events(self, gone: list[_Gone]) -> list[_Event]:
        by_group: dict[tuple[str, str], list[_Gone]] = defaultdict(list)
        for g in gone:
            by_group[(g.o["coin"], g.status)].append(g)

        events = []
        for (_coin, status), rows in by_group.items():
            oids = [g.oid for g in rows]
            items = [(g.o, g.cls) for g in rows]
            ts = min(g.ts for g in rows)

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
