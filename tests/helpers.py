from __future__ import annotations


def fill(coin="ETH", side="B", sz="1", px="100", start="0", tid=1, oid=1, time=1_000, **extra):
    f = {
        "coin": coin, "px": px, "sz": sz, "side": side, "time": time, "startPosition": start,
        "dir": extra.pop("dir", "Open Long"), "closedPnl": "0.0", "hash": "0x0", "oid": oid,
        "crossed": True, "fee": "0.1", "tid": tid, "feeToken": "USDC", "twapId": None,
    }
    f.update(extra)
    return f


def order(oid=1, coin="ETH", side="B", sz="1", px="100", ts=1_000, otype="Limit", **extra):
    o = {
        "coin": coin, "side": side, "limitPx": px, "sz": sz, "oid": oid, "timestamp": ts,
        "triggerCondition": "N/A", "isTrigger": False, "triggerPx": "0.0", "children": [],
        "isPositionTpsl": False, "reduceOnly": False, "orderType": otype, "origSz": sz,
        "tif": "Gtc", "cloid": None,
    }
    o.update(extra)
    return o
