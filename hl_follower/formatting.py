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


def format_trade(t: TradeGroup, pos: dict | None, tz: tzinfo) -> str:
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

    if t.liquidation:
        lines.insert(0, "💀 <b>ЛИКВИДАЦИЯ</b>")
    if not t.spot and t.kind in ("reduce", "close", "flip"):
        lines.append(f"PnL: {esc(usd(t.closed_pnl, sign=True))}")
    if t.twap:
        lines.append("TWAP")

    fee_text = usd(t.fee) if t.fee_token == "USDC" else f"{num(t.fee)} {t.fee_token}"
    fee = f"Комиссия: {esc(fee_text)}"
    lines.append(f"{fee} · {esc(fmt_time(t.time, tz))}")
    return "\n".join(line for line in lines if line)


def format_order(o: dict, tz: tzinfo) -> str:
    otype = o.get("orderType", "")
    lower = otype.lower()
    is_trigger = bool(o.get("isTrigger"))
    side = o["side"]
    closes = "LONG" if side == "A" else "SHORT"  # which position a SELL/BUY would reduce
    coin = f"<b>{esc(o['coin'])}</b>"

    if lower.startswith("take profit"):
        title = "🎯 <b>Тейк-профит</b>"
    elif lower.startswith("stop"):
        title = "🛑 <b>Стоп-лосс</b>"
    elif is_trigger:
        title = "⏰ <b>Триггер-ордер</b>"
    else:
        title = "📝 <b>Новый ордер</b>"
    lines = [f"{title} · {coin}"]

    size = Decimal(str(o.get("sz", 0)))
    limit_px = Decimal(str(o.get("limitPx", 0)))
    whole_position = bool(o.get("isPositionTpsl")) or (is_trigger and size == 0)
    size_text = "вся позиция" if whole_position else esc(num(size))

    head = f"{_side_word(side)} {esc(otype)} · {size_text}"
    if not is_trigger or "limit" in lower:
        head += f" @ {esc(px(limit_px))}"
    if not is_trigger and o.get("tif") and o["tif"] != "Gtc":
        head += f" ({esc(str(o['tif']).upper())})"
    lines.append(head)

    if is_trigger:
        cond = o.get("triggerCondition")
        trig = f"Триггер: {esc(cond) if cond and cond != 'N/A' else esc(px(o.get('triggerPx', 0)))}"
        if "market" in lower:
            trig += " → по рынку"
        lines.append(trig)
    elif not whole_position and size and limit_px:
        lines.append(f"Сумма: ~{esc(usd(size * limit_px))}")

    if o.get("reduceOnly"):
        lines.append(f"reduce-only (закрывает {closes})")
    elif whole_position:
        lines.append(f"закрывает {closes}")

    lines.append(esc(fmt_time(o.get("timestamp", 0), tz)))
    return "\n".join(lines)


def format_startup(wallet: str, positions: list[dict] | None, n_orders: int | None, interval: float) -> str:
    lines = ["🤖 <b>Мониторинг запущен</b>", f"Кошелёк: <code>{esc(wallet)}</code>", f"Опрос: каждые {interval:g} с"]
    if positions is not None:
        if positions:
            lines.append(f"Открытые позиции ({len(positions)}):")
            for p in positions:
                size = Decimal(str(p["szi"]))
                lev = _leverage(p)
                lines.append(
                    f"• {esc(p['coin'])} {_pos_side(size)} {esc(num(abs(size)))} @ {esc(px(p['entryPx']))}"
                    + (f" ({esc(lev)})" if lev else "")
                )
        else:
            lines.append("Открытых позиций нет")
    if n_orders is not None:
        lines.append(f"Открытых ордеров: {n_orders}")
    return "\n".join(lines)
