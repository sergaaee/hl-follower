"""Turn raw Hyperliquid fills into trade events (open / increase / reduce / close / flip / spot)."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Iterable

from .hyperliquid import is_spot_coin

ZERO = Decimal(0)
IGNORED_DIRS = {"Spot Dust Conversion"}


@dataclass
class TradeGroup:
    coin: str
    key: str
    side: str  # "B" buy / "A" sell
    size: Decimal
    avg_px: Decimal
    fee: Decimal
    fee_token: str
    closed_pnl: Decimal
    time: int
    tids: list[int] = field(default_factory=list)
    direction: str = ""  # Hyperliquid's own label, e.g. "Open Long"
    spot: bool = False
    liquidation: bool = False
    twap: bool = False
    oid: int | None = None  # the order that produced the fills (None for TWAP slices)
    taker: bool = True  # False when a resting order was filled (maker)
    start_pos: Decimal = ZERO
    end_pos: Decimal = ZERO

    @property
    def notify(self) -> bool:
        return self.direction not in IGNORED_DIRS

    @property
    def kind(self) -> str:
        if self.spot:
            return "spot"
        s, e = self.start_pos, self.end_pos
        if s == 0 and e != 0:
            return "open"
        if s != 0 and e == 0:
            return "close"
        if s * e < 0:
            return "flip"
        return "increase" if abs(e) > abs(s) else "reduce"

    @property
    def notional(self) -> Decimal:
        return self.size * self.avg_px


def _signed(fill: dict) -> Decimal:
    sz = Decimal(str(fill["sz"]))
    return sz if fill["side"] == "B" else -sz


def _chain_start(fills: list[dict]) -> Decimal:
    """Position size before the first fill of the group.

    Fills of one order can share a timestamp, so instead of trusting their order we find the fill
    whose startPosition is not the result of any other fill in the group.
    """
    starts = [Decimal(str(f["startPosition"])) for f in fills]
    ends = {s + _signed(f) for s, f in zip(starts, fills)}
    for s in starts:
        if s not in ends:
            return s
    return starts[0]


def group_fills(fills: Iterable[dict]) -> list[TradeGroup]:
    """Aggregate fills belonging to one order (or one TWAP) into a single trade event."""
    buckets: dict[str, list[dict]] = defaultdict(list)
    for f in fills:
        key = f"twap:{f['twapId']}" if f.get("twapId") else f"oid:{f.get('oid', f['tid'])}"
        buckets[key].append(f)

    groups: list[TradeGroup] = []
    for key, fs in buckets.items():
        fs.sort(key=lambda f: (f["time"], f["tid"]))
        total = sum((Decimal(str(f["sz"])) for f in fs), ZERO)
        if total == 0:
            continue
        notional = sum((Decimal(str(f["sz"])) * Decimal(str(f["px"])) for f in fs), ZERO)
        coin = fs[0]["coin"]
        spot = is_spot_coin(coin)
        start = ZERO if spot else _chain_start(fs)
        net = sum((_signed(f) for f in fs), ZERO)
        groups.append(
            TradeGroup(
                coin=coin,
                key=key,
                side=fs[0]["side"],
                size=total,
                avg_px=notional / total,
                fee=sum((Decimal(str(f.get("fee", 0))) for f in fs), ZERO),
                fee_token=fs[0].get("feeToken", "USDC"),
                closed_pnl=sum((Decimal(str(f.get("closedPnl", 0))) for f in fs), ZERO),
                time=fs[0]["time"],
                tids=[f["tid"] for f in fs],
                direction=fs[0].get("dir", ""),
                spot=spot,
                liquidation=any(f.get("liquidation") for f in fs),
                twap=bool(fs[0].get("twapId")),
                oid=None if fs[0].get("twapId") else fs[0].get("oid"),
                taker=any(f.get("crossed", True) for f in fs),
                start_pos=start,
                end_pos=ZERO if spot else start + net,
            )
        )
    groups.sort(key=lambda g: g.time)
    return groups


def close_origin(order: dict, g: TradeGroup) -> str:
    """What closed (part of) a position: 'tp', 'sl', 'tp_limit', 'limit' or 'manual'.

    `order` is the order that produced the fills (orderStatus of the fill's oid). Hyperliquid keeps the
    original oid when a trigger order fires, so a triggered take-profit/stop is still typed as such.
    """
    otype = order.get("orderType", "").lower()
    if otype.startswith("take profit"):
        return "tp"
    if otype.startswith("stop"):
        return "sl"
    if otype == "limit" and not g.taker:  # a resting limit order was hit: a ladder take-profit when in profit
        return "tp_limit" if g.closed_pnl > 0 else "limit"
    return "manual"  # market / IOC orders sent by the trader
