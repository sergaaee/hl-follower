"""Telegram (HTML parse mode) message formatting."""
from __future__ import annotations

import html
import logging
from datetime import datetime, timezone, tzinfo
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .trades import TradeGroup


def make_tz(name: str) -> tzinfo:
    if name.upper() == "UTC":
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - unknown zone or no tz database installed
        logging.getLogger(__name__).warning(
            "Часовой пояс %r недоступен (опечатка или нет tzdata: pip install tzdata) — использую UTC", name
        )
        return timezone.utc


def esc(value: Any) -> str:
    return html.escape(str(value), quote=False)


def num(value: Any) -> str:
    """Decimal as plain text without trailing zeros or exponent: '52060.0' -> '52060'."""
    d = Decimal(str(value))
    if d == 0:
        return "0"
    return format(d.normalize(), "f")


def px(value: Any, sig: int = 6) -> str:
    """Price rounded to `sig` significant digits (VWAP/liquidation prices have absurd tails).

    The integer part is never rounded: 56050.388768... -> 56050.4, 1234567.89 -> 1234568.
    """
    d = Decimal(str(value))
    if d == 0:
        return "0"
    exp = min(d.adjusted() - sig + 1, 0)
    return num(d.quantize(Decimal(1).scaleb(exp), rounding=ROUND_HALF_UP))


def usd(value: Any, *, sign: bool = False) -> str:
    d = Decimal(str(value))
    text = f"${abs(d):,.2f}"
    if d < 0:
        return "-" + text
    return ("+" + text) if sign and d > 0 else text


def fmt_time(ms: int, tz: tzinfo) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=tz).strftime("%d.%m %H:%M:%S %Z")


def _side_word(side: str) -> str:
    return "BUY" if side == "B" else "SELL"


def _pos_side(size: Decimal) -> str:
    return "LONG" if size > 0 else "SHORT"


def _leverage(pos: dict) -> str:
    lev = pos.get("leverage") or {}
    if not lev:
        return ""
    return f"{lev.get('value')}x {lev.get('type', '')}".strip()


def _position_line(pos: dict | None) -> str | None:
    if not pos:
        return None
    parts = []
    if _leverage(pos):
        parts.append(f"Плечо: {esc(_leverage(pos))}")
    if pos.get("liquidationPx"):
        parts.append(f"ликвидация: {esc(px(pos['liquidationPx']))}")
    if pos.get("marginUsed"):
        parts.append(f"маржа: {esc(usd(pos['marginUsed']))}")
    return " · ".join(parts) or None


def format_trade(
    t: TradeGroup,
    pos: dict | None,
    tz: tzinfo,
    origin: str | None = None,
    protective: list[tuple[dict, str]] | None = None,
) -> str:
    """origin: how a closing fill happened (key of ORIGIN_LINES); protective: stop/take orders (order, class)
    placed together with a new position, reported in the same message instead of one message each."""
    coin = f"<b>{esc(t.coin)}</b>"
    fill_line = f"{esc(num(t.size))} @ {esc(px(t.avg_px))} (~{esc(usd(t.notional))})"
    lines: list[str] = []

    if t.spot:
        lines.append(f"🛒 <b>Spot {_side_word(t.side)}</b> · {coin}")
        lines.append(fill_line)
    elif t.kind == "open":
        side = _pos_side(t.end_pos)
        icon = "🟢" if side == "LONG" else "🔴"
        lines.append(f"{icon} <b>Новая позиция</b> · {side} {coin}")
        lines.append(f"Вход: {esc(px(t.avg_px))} · размер: {esc(num(abs(t.end_pos)))} (~{esc(usd(t.notional))})")
        lines.append(_position_line(pos) or "")
    elif t.kind == "increase":
        lines.append(f"➕ <b>Увеличение позиции</b> · {_pos_side(t.end_pos)} {coin}")
        lines.append(f"Добавлено: {fill_line}")
        total = f"Позиция: {esc(num(abs(t.end_pos)))}"
        if pos and pos.get("entryPx"):
            total += f" · ср. вход: {esc(px(pos['entryPx']))}"
        lines.append(total)
        lines.append(_position_line(pos) or "")
    elif t.kind == "reduce":
        lines.append(f"➖ <b>Частичное закрытие</b> · {_pos_side(t.start_pos)} {coin}")
        lines.append(f"Закрыто: {fill_line}")
        lines.append(f"Остаток: {esc(num(abs(t.end_pos)))}")
    elif t.kind == "close":
        lines.append(f"✅ <b>Позиция закрыта</b> · {_pos_side(t.start_pos)} {coin}")
        lines.append(f"Закрыто: {fill_line}")
    else:  # flip
        lines.append(
            f"🔄 <b>Разворот позиции</b> · {_pos_side(t.start_pos)} → {_pos_side(t.end_pos)} {coin}"
        )
        lines.append(f"{_side_word(t.side)} {fill_line}")
        lines.append(f"Было: {esc(num(abs(t.start_pos)))} · стало: {esc(num(abs(t.end_pos)))}")
        lines.append(_position_line(pos) or "")

    if protective:
        lines.append("Выставлено на позицию:")
        lines += [_protective_line(o, cls) for o, cls in protective]
    if t.liquidation:
        lines.insert(0, "💀 <b>ЛИКВИДАЦИЯ</b>")
    elif origin in ORIGIN_LINES and t.kind in ("reduce", "close", "flip"):
        lines.insert(1, ORIGIN_LINES[origin])
    if not t.spot and t.kind in ("reduce", "close", "flip"):
        lines.append(f"PnL: {esc(usd(t.closed_pnl, sign=True))}")
    if t.twap:
        lines.append("TWAP")

    fee_text = usd(t.fee) if t.fee_token == "USDC" else f"{num(t.fee)} {t.fee_token}"
    fee = f"Комиссия: {esc(fee_text)}"
    lines.append(f"{fee} · {esc(fmt_time(t.time, tz))}")
    return "\n".join(line for line in lines if line)


# class key -> (icon, noun). Messages say "Выставлен <noun>" / "Отменён <noun>" so that nobody mistakes
# a freshly placed stop-loss for a triggered one.
ORDER_CLASSES = {
    "sl": ("🛑", "стоп-лосс"),
    "tp": ("🎯", "тейк-профит"),
    "tp_limit": ("🎯", "тейк-профит (лимитный)"),
    "trigger": ("⏰", "триггер-ордер"),
    "close_limit": ("📤", "лимитный ордер на закрытие"),
    "plain": ("📝", "ордер"),
}

# what closed the position (see trades.close_origin) -> line shown under the headline
ORIGIN_LINES = {
    "tp": "🎯 По тейк-профиту",
    "tp_limit": "🎯 По тейк-профиту (лимитный ордер)",
    "sl": "🛑 По стоп-лоссу",
    "limit": "📤 По лимитному ордеру",
    "manual": "👤 Вручную (рыночный ордер)",
}

# status reported by Hyperliquid's orderStatus -> human reason. None = cancelled by the user.
CANCEL_REASONS = {
    "canceled": None,
    "reduceOnlyCanceled": "позиция закрыта или уменьшена — reduce-only ордер снят автоматически",
    "siblingFilledCanceled": "сработал парный ордер (стоп/тейк)",
    "marginCanceled": "не хватает маржи",
    "liquidatedCanceled": "ликвидация",
    "selfTradeCanceled": "защита от самосделки",
    "openInterestCapCanceled": "достигнут лимит open interest",
    "delistedCanceled": "актив снят с торгов",
    "scheduledCancel": "сработала запланированная отмена (dead man's switch)",
    "vaultWithdrawalCanceled": "вывод средств из вольта",
}
MAX_LISTED_CANCELS = 10


def is_trigger_order(o: dict) -> bool:
    return bool(o.get("isTrigger")) or o.get("orderType", "").lower().startswith(("stop", "take profit"))


def needs_position_context(o: dict) -> bool:
    """A reduce-only resting limit order may be a take-profit: deciding needs the position's entry price."""
    return bool(o.get("reduceOnly")) and not is_trigger_order(o)


def order_class(o: dict, pos: dict | None = None) -> str:
    """Stop-loss / take-profit / trigger / take-profit-by-limit / closing limit / plain order."""
    lower = o.get("orderType", "").lower()
    if lower.startswith("take profit"):
        return "tp"
    if lower.startswith("stop"):
        return "sl"
    if o.get("isTrigger"):
        return "trigger"
    if o.get("reduceOnly"):
        return "tp_limit" if _on_profit_side(o, pos) else "close_limit"
    return "plain"


def _on_profit_side(o: dict, pos: dict | None) -> bool:
    """Reduce-only limit that closes the position at a better price than its entry = a take-profit."""
    if not pos or not pos.get("entryPx") or not pos.get("szi"):
        return False
    size, entry, price = Decimal(str(pos["szi"])), Decimal(str(pos["entryPx"])), Decimal(str(o["limitPx"]))
    if o["side"] == "A" and size > 0:  # selling a long
        return price > entry
    if o["side"] == "B" and size < 0:  # buying back a short
        return price < entry
    return False


def _order_lines(o: dict) -> list[str]:
    otype = o.get("orderType", "")
    lower = otype.lower()
    trigger = is_trigger_order(o)
    side = o["side"]
    closes = "LONG" if side == "A" else "SHORT"  # which position a SELL/BUY would reduce
    size = Decimal(str(o.get("sz", 0)))
    limit_px = Decimal(str(o.get("limitPx", 0)))
    whole_position = bool(o.get("isPositionTpsl")) or (trigger and size == 0)

    head = f"{_side_word(side)} {esc(otype)} · {'вся позиция' if whole_position else esc(num(size))}"
    if not trigger or "limit" in lower:
        head += f" @ {esc(px(limit_px))}"
    if not trigger and o.get("tif") and o["tif"] != "Gtc":
        head += f" ({esc(str(o['tif']).upper())})"
    lines = [head]

    if trigger:
        cond = o.get("triggerCondition")
        shown = esc(cond) if cond and cond not in ("N/A", "Triggered") else esc(px(o.get("triggerPx", 0)))
        lines.append(f"Триггер: {shown}" + (" → по рынку" if "market" in lower else ""))
    elif not whole_position and size and limit_px:
        lines.append(f"Сумма: ~{esc(usd(size * limit_px))}")

    if o.get("reduceOnly"):
        lines.append(f"reduce-only (закрывает {closes})")
    elif whole_position:
        lines.append(f"закрывает {closes}")
    return lines


def _order_detail(o: dict) -> str:
    """'триггер 1565.8 · вся позиция' for trigger orders, '0.05 @ 1650' for limits."""
    size = Decimal(str(o.get("sz", 0)))
    trigger = is_trigger_order(o)
    whole = bool(o.get("isPositionTpsl")) or (trigger and size == 0)
    size_text = "вся позиция" if whole else num(size)
    if trigger and "limit" not in o.get("orderType", "").lower():
        return f"триггер {px(o.get('triggerPx', 0))} · {size_text}"
    return f"{size_text} @ {px(o.get('limitPx', 0))}"


def _protective_line(o: dict, cls: str) -> str:
    icon, noun = ORDER_CLASSES[cls]
    return f"{icon} {noun[0].upper() + noun[1:]}: {esc(_order_detail(o))}"


BREAKEVEN_TOLERANCE = Decimal("0.003")  # a stop within 0.3% of the entry price is a break-even stop


def is_breakeven(stop: dict, pos: dict | None) -> bool:
    if not pos or not pos.get("entryPx"):
        return False
    entry, trigger = Decimal(str(pos["entryPx"])), Decimal(str(stop.get("triggerPx", 0)))
    return entry > 0 and trigger > 0 and abs(trigger - entry) / entry <= BREAKEVEN_TOLERANCE


def format_order_moved(old: dict, new: dict, cls: str, pos: dict | None, tz: tzinfo) -> str:
    """A stop/take cancelled and re-placed within seconds: one message instead of 'cancelled' + 'placed'."""
    icon, noun = ORDER_CLASSES[cls]
    coin = f"<b>{esc(new['coin'])}</b>"
    if cls == "sl" and is_breakeven(new, pos):
        title = f"🛡 <b>Стоп-лосс перенесён в безубыток</b> · {coin}"
    else:
        title = f"🔀 <b>{noun[0].upper() + noun[1:]} перенесён</b> · {coin}"
    lines = [title, f"Было: {esc(_order_detail(old))}", f"Стало: {esc(_order_detail(new))}"]
    if cls == "sl" and pos and pos.get("entryPx"):
        lines.append(f"Цена входа: {esc(px(pos['entryPx']))}")
    lines.append(esc(fmt_time(new.get("timestamp", 0), tz)))
    return "\n".join(lines)


def format_order(o: dict, tz: tzinfo, cls: str | None = None) -> str:
    icon, noun = ORDER_CLASSES[cls or order_class(o)]
    lines = [f"{icon} <b>Выставлен {noun}</b> · <b>{esc(o['coin'])}</b>", *_order_lines(o)]
    lines.append(esc(fmt_time(o.get("timestamp", 0), tz)))
    return "\n".join(lines)


def _short_order(o: dict, cls: str) -> str:
    noun = ORDER_CLASSES[cls][1]
    size = Decimal(str(o.get("sz", 0)))
    whole = bool(o.get("isPositionTpsl")) or (is_trigger_order(o) and size == 0)
    lower = o.get("orderType", "").lower()
    where = (
        f"триггер {px(o.get('triggerPx', 0))}"
        if is_trigger_order(o) and "limit" not in lower
        else f"@ {px(o.get('limitPx', 0))}"
    )
    return f"{noun} {_side_word(o['side'])} {'вся позиция' if whole else num(size)} {where}"


def format_cancellations(items: list[tuple[dict, str]], status: str, ts: int, tz: tzinfo) -> str:
    """items: (order snapshot, class key) of orders of ONE coin that vanished with the same status."""
    reason = CANCEL_REASONS.get(status, status)  # unknown statuses are shown raw
    coin = f"<b>{esc(items[0][0]['coin'])}</b>"
    if len(items) == 1:
        o, cls = items[0]
        lines = [f"🚫 <b>Отменён {ORDER_CLASSES[cls][1]}</b> · {coin}", *_order_lines(o)]
    else:
        lines = [f"🚫 <b>Отменено ордеров: {len(items)}</b> · {coin}"]
        lines += [f"• {esc(_short_order(o, cls))}" for o, cls in items[:MAX_LISTED_CANCELS]]
        if len(items) > MAX_LISTED_CANCELS:
            lines.append(f"… и ещё {len(items) - MAX_LISTED_CANCELS}")
    if reason:
        lines.append(f"Причина: {esc(reason)}")
    lines.append(esc(fmt_time(ts, tz)))
    return "\n".join(lines)
