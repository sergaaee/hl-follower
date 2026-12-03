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


class StartupTests(unittest.TestCase):
    def test_startup(self):
        pos = [{"coin": "xyz:XYZ100", "szi": "-0.0262", "entryPx": "27190.0", "leverage": {"type": "cross", "value": 10}}]
        t = F.format_startup("0xabc", pos, 5, 60)
        self.assertIn("Опрос: каждые 60 с", t)
        self.assertIn("• xyz:XYZ100 SHORT 0.0262 @ 27190 (10x cross)", t)
        self.assertIn("Открытых ордеров: 5", t)
        self.assertIn("Открытых позиций нет", F.format_startup("0xabc", [], 0, 60))
        self.assertNotIn("позиц", F.format_startup("0xabc", None, None, 60))


if __name__ == "__main__":
    unittest.main()
