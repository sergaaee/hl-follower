import unittest
from datetime import timezone

from hl_follower import formatting as F
from hl_follower.trades import group_fills
from tests.helpers import fill, order

UTC = timezone.utc


class NumberTests(unittest.TestCase):
    def test_num(self):
        self.assertEqual(F.num("52060.0"), "52060")
        self.assertEqual(F.num("0.0139"), "0.0139")
        self.assertEqual(F.num("0.0"), "0")
        self.assertEqual(F.num("1E+3"), "1000")

    def test_px_rounds_tails_but_never_the_integer_part(self):
        self.assertEqual(F.px("56050.38876889848812095032397"), "56050.4")
        self.assertEqual(F.px("86.1886482281763180639585134"), "86.1886")
        self.assertEqual(F.px("171.5944980594"), "171.594")
        self.assertEqual(F.px("1234567.891"), "1234568")
        self.assertEqual(F.px("59619.0"), "59619")
        self.assertEqual(F.px("0.00001234567"), "0.0000123457")  # 6 significant digits

    def test_usd(self):
        self.assertEqual(F.usd("1594.915707"), "$1,594.92")
        self.assertEqual(F.usd("-1.1774", sign=True), "-$1.18")
        self.assertEqual(F.usd("1.4", sign=True), "+$1.40")


class TradeTextTests(unittest.TestCase):
    def text(self, *fills, pos=None):
        return F.format_trade(group_fills(fills)[0], pos, UTC)

    def test_new_position_with_context(self):
        pos = {"leverage": {"type": "cross", "value": 10}, "liquidationPx": "171.5944980594", "marginUsed": "88.51"}
        t = self.text(fill(coin="xyz:CL", side="A", sz="10.413", px="86.1886482281763", start="0", dir="Open Short"), pos=pos)
        self.assertIn("Новая позиция</b> · SHORT <b>xyz:CL</b>", t)
        self.assertIn("Вход: 86.1886 · размер: 10.413", t)
        self.assertIn("Плечо: 10x cross · ликвидация: 171.594 · маржа: $88.51", t)

    def test_close_has_pnl_and_dollar_fee(self):
        t = self.text(fill(side="A", sz="1", px="90", start="1", dir="Close Long", closedPnl="-10.5", fee="0.4"))
        self.assertIn("Позиция закрыта</b> · LONG", t)
        self.assertIn("PnL: -$10.50", t)
        self.assertIn("Комиссия: $0.40", t)

    def test_liquidation_banner(self):
        t = self.text(fill(side="A", sz="1", start="1", dir="Liquidated Cross Long", liquidation={"x": 1}))
        self.assertTrue(t.startswith("💀 <b>ЛИКВИДАЦИЯ</b>"))

    def test_html_is_escaped(self):
        t = self.text(fill(coin="<b>&", sz="1", start="0"))
        self.assertIn("&lt;b&gt;&amp;", t)
        self.assertNotIn("<b>&<", t)

    def test_time_uses_timezone(self):
        from zoneinfo import ZoneInfo

        t = F.fmt_time(1796301054883, ZoneInfo("Europe/Moscow"))
        self.assertTrue(t.endswith("MSK"), t)


class OrderTextTests(unittest.TestCase):
    def test_limit(self):
        t = F.format_order(order(sz="0.5", px="1500", tif="Alo"), UTC)
        self.assertIn("📝 <b>Новый ордер</b> · <b>ETH</b>", t)
        self.assertIn("BUY Limit · 0.5 @ 1500 (ALO)", t)
        self.assertIn("Сумма: ~$750.00", t)

    def test_stop_loss_for_long(self):
        o = order(side="A", sz="0.0", otype="Stop Market", isTrigger=True, isPositionTpsl=True, reduceOnly=True,
                  triggerPx="50000.0", triggerCondition="Price below 50000")
        t = F.format_order(o, UTC)
        self.assertIn("🛑 <b>Стоп-лосс</b>", t)
        self.assertIn("SELL Stop Market · вся позиция", t)
        self.assertIn("Триггер: Price below 50000 → по рынку", t)
        self.assertIn("reduce-only (закрывает LONG)", t)

    def test_take_profit_limit_shows_limit_price(self):
        o = order(side="B", sz="2", px="80", otype="Take Profit Limit", isTrigger=True, reduceOnly=True,
                  triggerPx="81", triggerCondition="Price below 81")
        t = F.format_order(o, UTC)
        self.assertIn("🎯 <b>Тейк-профит</b>", t)
        self.assertIn("BUY Take Profit Limit · 2 @ 80", t)
        self.assertIn("закрывает SHORT", t)
        self.assertNotIn("по рынку", t)


class OrderClassTests(unittest.TestCase):
    POS_LONG = {"szi": "1", "entryPx": "100"}
    POS_SHORT = {"szi": "-1", "entryPx": "100"}

    def limit(self, side, px, **kw):
        return order(side=side, px=px, reduceOnly=True, **kw)

    def test_trigger_types_are_named_exactly(self):
        self.assertEqual(F.order_class(order(otype="Stop Market", isTrigger=True)), "sl")
        self.assertEqual(F.order_class(order(otype="Stop Limit", isTrigger=True)), "sl")
        self.assertEqual(F.order_class(order(otype="Take Profit Market", isTrigger=True)), "tp")
        self.assertEqual(F.order_class(order(otype="Take Profit Limit", isTrigger=True)), "tp")
        # classification must not depend on the isTrigger flag
        self.assertEqual(F.order_class(order(otype="Take Profit Market", isTrigger=False)), "tp")

    def test_reduce_only_limit_on_profit_side_is_a_take_profit(self):
        self.assertEqual(F.order_class(self.limit("A", "110"), self.POS_LONG), "tp_limit")
        self.assertEqual(F.order_class(self.limit("B", "90"), self.POS_SHORT), "tp_limit")

    def test_reduce_only_limit_elsewhere_is_just_a_closing_order(self):
        self.assertEqual(F.order_class(self.limit("A", "95"), self.POS_LONG), "close_limit")
        self.assertEqual(F.order_class(self.limit("B", "105"), self.POS_SHORT), "close_limit")
        self.assertEqual(F.order_class(self.limit("A", "110"), None), "close_limit")
        self.assertEqual(F.order_class(self.limit("A", "110"), self.POS_SHORT), "close_limit")

    def test_plain_limit_and_generic_trigger(self):
        self.assertEqual(F.order_class(order()), "plain")
        self.assertEqual(F.order_class(order(otype="Something Else", isTrigger=True)), "trigger")

    def test_titles(self):
        t = F.format_order(self.limit("A", "110", sz="0.5"), UTC, "tp_limit")
        self.assertIn("🎯 <b>Тейк-профит (лимитный)</b>", t)
        self.assertIn("SELL Limit · 0.5 @ 110", t)
        self.assertIn("🎯 <b>Тейк-профит</b>", F.format_order(order(otype="Take Profit Market", isTrigger=True, triggerPx="1"), UTC))
        self.assertIn("🛑 <b>Стоп-лосс</b>", F.format_order(order(otype="Stop Market", isTrigger=True, triggerPx="1"), UTC))


class CancellationTextTests(unittest.TestCase):
    def test_manual_cancel_of_a_plain_order(self):
        t = F.format_cancellations([(order(coin="BTC", sz="0.01101", px="51000"), "plain")], "canceled", 1796306939853, UTC)
        self.assertIn("🚫 <b>Отменён ордер</b> · <b>BTC</b>", t)
        self.assertIn("BUY Limit · 0.01101 @ 51000", t)
        self.assertNotIn("Причина", t)  # a cancel by the user needs no explanation

    def test_cancel_names_the_kind_of_order(self):
        sl = order(side="A", sz="0.0", otype="Stop Market", isTrigger=True, isPositionTpsl=True, triggerPx="48000")
        t = F.format_cancellations([(sl, "sl")], "canceled", 1, UTC)
        self.assertIn("🚫 <b>Отменён стоп-лосс</b>", t)
        self.assertIn("Триггер: 48000 → по рынку", t)
        t = F.format_cancellations([(order(side="A", otype="Take Profit Market", isTrigger=True, triggerPx="9"), "tp")], "canceled", 1, UTC)
        self.assertIn("🚫 <b>Отменён тейк-профит</b>", t)

    def test_automatic_reasons(self):
        o = [(order(), "plain")]
        self.assertIn("Причина: сработал парный ордер", F.format_cancellations(o, "siblingFilledCanceled", 1, UTC))
        self.assertIn("Причина: позиция закрыта", F.format_cancellations(o, "reduceOnlyCanceled", 1, UTC))
        self.assertIn("Причина: someNewCanceled", F.format_cancellations(o, "someNewCanceled", 1, UTC))

    def test_a_ladder_is_one_message(self):
        items = [(order(oid=i, side="A", sz="1", px=str(100 + i), reduceOnly=True), "tp_limit") for i in range(12)]
        t = F.format_cancellations(items, "reduceOnlyCanceled", 1, UTC)
        self.assertIn("Отменено ордеров: 12", t)
        self.assertEqual(t.count("• тейк-профит (лимитный) SELL 1 @"), 10)
        self.assertIn("… и ещё 2", t)

    def test_trigger_in_a_list_shows_trigger_price(self):
        sl = order(side="A", sz="0.0", otype="Stop Market", isTrigger=True, isPositionTpsl=True, triggerPx="48000")
        t = F.format_cancellations([(sl, "sl"), (order(), "plain")], "canceled", 1, UTC)
        self.assertIn("• стоп-лосс SELL вся позиция триггер 48000", t)


if __name__ == "__main__":
    unittest.main()
