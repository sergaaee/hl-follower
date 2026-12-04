import unittest
from decimal import Decimal as D

from hl_follower.trades import close_origin, group_fills
from tests.helpers import fill


class GroupFillsTests(unittest.TestCase):
    def kind(self, *fills):
        groups = group_fills(fills)
        self.assertEqual(len(groups), 1)
        return groups[0]

    def test_open(self):
        g = self.kind(fill(sz="0.5", start="0"))
        self.assertEqual((g.kind, g.start_pos, g.end_pos), ("open", 0, D("0.5")))

    def test_open_short(self):
        g = self.kind(fill(side="A", sz="2", start="0", dir="Open Short"))
        self.assertEqual((g.kind, g.end_pos), ("open", D("-2")))

    def test_increase_and_reduce(self):
        self.assertEqual(self.kind(fill(sz="1", start="2")).kind, "increase")
        self.assertEqual(self.kind(fill(side="A", sz="1", start="3", dir="Close Long")).kind, "reduce")

    def test_close(self):
        g = self.kind(fill(side="A", sz="3", start="3", dir="Close Long"))
        self.assertEqual((g.kind, g.end_pos), ("close", 0))

    def test_flip(self):
        g = self.kind(fill(side="A", sz="5", start="2", dir="Long > Short"))
        self.assertEqual((g.kind, g.end_pos), ("flip", D("-3")))

    def test_multi_fill_order_with_identical_timestamps_in_any_order(self):
        # real case: one market close of 0.5317 ETH executed as three fills in the same millisecond
        fs = [
            fill(side="A", sz="0.203", px="1507.2", start="0.203", tid=3, oid=9, time=5, dir="Close Long", closedPnl="-1.1774", fee="0.132175"),
            fill(side="A", sz="0.2956", px="1507.2", start="0.4986", tid=2, oid=9, time=5, dir="Close Long", closedPnl="-1.71448", fee="0.192468"),
            fill(side="A", sz="0.0331", px="1507.2", start="0.5317", tid=1, oid=9, time=5, dir="Close Long", closedPnl="-0.19198", fee="0.021551"),
        ]
        for order_ in (fs, fs[::-1], [fs[1], fs[2], fs[0]]):
            g = self.kind(*order_)
            self.assertEqual((g.kind, g.start_pos, g.end_pos, g.size), ("close", D("0.5317"), 0, D("0.5317")))
            self.assertEqual(g.closed_pnl, D("-3.08386"))
            self.assertEqual(g.fee, D("0.346194"))

    def test_vwap(self):
        g = self.kind(fill(sz="1", px="100", tid=1, oid=7), fill(sz="3", px="200", tid=2, oid=7, start="1"))
        self.assertEqual(g.avg_px, D("175"))

    def test_different_orders_are_separate_events(self):
        gs = group_fills([fill(oid=1, tid=1, time=1), fill(oid=2, tid=2, time=2, start="1")])
        self.assertEqual([g.kind for g in gs], ["open", "increase"])

    def test_twap_slices_are_grouped(self):
        gs = group_fills([fill(oid=1, tid=1, twapId=77), fill(oid=2, tid=2, twapId=77, start="1")])
        self.assertEqual(len(gs), 1)
        self.assertTrue(gs[0].twap)

    def test_spot_and_dust(self):
        buy = group_fills([fill(coin="PURR/USDC", dir="Buy", start="0")])[0]
        self.assertEqual(buy.kind, "spot")
        self.assertTrue(buy.notify)
        dust = group_fills([fill(coin="@5", dir="Spot Dust Conversion")])[0]
        self.assertFalse(dust.notify)

    def test_liquidation_flag(self):
        g = self.kind(fill(side="A", sz="1", start="1", dir="Liquidated Cross Long", liquidation={"markPx": "1"}))
        self.assertTrue(g.liquidation)

    def test_hip3_coin_is_a_perp(self):
        g = self.kind(fill(coin="xyz:CL", sz="2", start="0"))
        self.assertFalse(g.spot)
        self.assertEqual(g.kind, "open")


class CloseOriginTests(unittest.TestCase):
    def origin(self, order_type, crossed=True, pnl="1"):
        g = group_fills([fill(side="A", sz="1", start="1", dir="Close Long", closedPnl=pnl, crossed=crossed)])[0]
        return close_origin({"orderType": order_type}, g)

    def test_trigger_orders(self):
        self.assertEqual(self.origin("Take Profit Market"), "tp")
        self.assertEqual(self.origin("Take Profit Limit"), "tp")
        self.assertEqual(self.origin("Stop Market", pnl="-5"), "sl")
        self.assertEqual(self.origin("Stop Limit"), "sl")

    def test_resting_limit_orders(self):
        self.assertEqual(self.origin("Limit", crossed=False, pnl="2"), "tp_limit")
        self.assertEqual(self.origin("Limit", crossed=False, pnl="-2"), "limit")
        self.assertEqual(self.origin("Limit", crossed=False, pnl="0"), "limit")

    def test_orders_the_trader_sent_to_execute_now_are_manual(self):
        self.assertEqual(self.origin("Market"), "manual")
        self.assertEqual(self.origin("Limit", crossed=True), "manual")  # IOC / crossing limit

    def test_group_remembers_oid_and_taker_flag(self):
        g = group_fills([fill(oid=77, crossed=False, tid=1), fill(oid=77, crossed=True, tid=2, start="1")])[0]
        self.assertEqual((g.oid, g.taker), (77, True))  # any taker fill makes the order a taker
        self.assertFalse(group_fills([fill(oid=1, crossed=False)])[0].taker)
        self.assertIsNone(group_fills([fill(oid=1, twapId=5)])[0].oid)


if __name__ == "__main__":
    unittest.main()
