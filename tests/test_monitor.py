import tempfile
import unittest
from datetime import timezone
from pathlib import Path

from hl_follower.hyperliquid import HyperliquidError
from hl_follower.monitor import OVERLAP_MS, Monitor, StateStore
from hl_follower.telegram import TelegramError
from tests.helpers import fill, order

NOW = 10_000_000_000


class FakeHL:
    def __init__(self):
        self.orders, self.fills, self.positions = [], [], {}
        self.fail = False
        self.fill_queries = []
        self.statuses = {}  # oid -> (status, ts) returned by order_status
        self.status_fail = False

    def open_orders(self):
        if self.fail:
            raise HyperliquidError("boom")
        return list(self.orders)

    def fills_since(self, start):
        self.fill_queries.append(start)
        return [f for f in self.fills if f["time"] >= start]

    def position(self, coin):
        return self.positions.get(coin)

    def order_status(self, oid):
        if self.status_fail:
            raise HyperliquidError("status down")
        return self.statuses.get(oid, ("unknownOid", 0))


class FakeNotifier:
    def __init__(self):
        self.sent, self.fail = [], False

    def send(self, text):
        if self.fail:
            raise TelegramError("down")
        self.sent.append(text)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.hl, self.tg = FakeHL(), FakeNotifier()
        self.clock = [NOW]
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.json"
        self.monitor = self.make()

    def make(self):
        return Monitor(self.hl, self.tg, StateStore(self.path), timezone.utc, now_ms=lambda: self.clock[0])

    def tick(self, minutes=1):
        self.clock[0] += minutes * 60_000
        return self.monitor.poll_once()

    def test_first_run_is_silent_and_remembers_existing(self):
        self.hl.orders = [order(oid=1)]
        self.hl.fills = [fill(tid=1, time=NOW - 1000)]
        self.assertEqual(self.monitor.poll_once(), 0)
        self.assertEqual(self.tg.sent, [])
        self.assertEqual(self.tick(), 0)  # still nothing: old order and fill are not "new"
        self.assertTrue(self.path.exists())

    def test_new_position_and_new_orders_are_reported_in_time_order(self):
        self.monitor.poll_once()
        t = NOW + 30_000
        self.hl.fills = [fill(coin="BTC", sz="0.1", px="50000", tid=5, oid=50, time=t, start="0")]
        self.hl.orders = [
            order(oid=51, coin="BTC", side="A", sz="0.0", otype="Stop Market", isTrigger=True, isPositionTpsl=True,
                  reduceOnly=True, triggerPx="48000", triggerCondition="Price below 48000", ts=t + 5),
            order(oid=52, coin="BTC", side="A", sz="0.1", px="55000", otype="Limit", reduceOnly=True, ts=t + 6),
        ]
        self.hl.positions["BTC"] = {"leverage": {"type": "cross", "value": 20}, "liquidationPx": "40000"}
        self.assertEqual(self.tick(), 3)
        self.assertIn("Новая позиция", self.tg.sent[0])
        self.assertIn("ликвидация: 40000", self.tg.sent[0])
        self.assertIn("Стоп-лосс", self.tg.sent[1])
        # reduce-only limit and no entry price in the position context -> cannot call it a take-profit
        self.assertIn("Лимитный ордер на закрытие", self.tg.sent[2])

    def test_nothing_is_reported_twice(self):
        self.monitor.poll_once()
        self.hl.fills = [fill(tid=1, time=NOW + 1000)]
        self.hl.orders = [order(oid=1)]
        self.assertEqual(self.tick(), 2)
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.tick(), 0)

    def test_state_survives_restart_and_catches_up_on_downtime(self):
        self.monitor.poll_once()
        self.hl.fills = [fill(tid=1, time=NOW + 1000)]
        self.tick()
        self.assertEqual(len(self.tg.sent), 1)

        # process dies; while it is down the wallet trades and places an order
        self.hl.fills.append(fill(tid=2, oid=2, time=NOW + 5 * 60_000, start="1"))
        self.hl.orders = [order(oid=9, ts=NOW + 6 * 60_000)]
        self.clock[0] += 60 * 60_000
        restarted = self.make()
        self.assertEqual(restarted.poll_once(), 2)  # only the new ones, no replay of tid=1
        self.assertEqual(len(self.tg.sent), 3)

    def test_telegram_failure_is_retried_without_loss_or_duplicates(self):
        self.monitor.poll_once()
        self.hl.fills = [fill(tid=1, oid=1, time=NOW + 1000), fill(tid=2, oid=2, time=NOW + 2000, start="1")]
        self.tg.fail = True
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.tg.sent, [])
        self.tg.fail = False
        self.assertEqual(self.tick(), 2)
        self.assertIn("Новая позиция", self.tg.sent[0])  # order preserved
        self.assertIn("Увеличение", self.tg.sent[1])
        self.assertEqual(self.tick(), 0)

    def test_failed_poll_window_is_not_advanced(self):
        self.monitor.poll_once()
        self.hl.fail = True
        with self.assertRaises(HyperliquidError):
            self.tick()
        self.hl.fail = False
        self.hl.fills = [fill(tid=1, time=NOW + 1000)]
        self.assertEqual(self.tick(), 1)

    def test_late_indexed_fill_inside_overlap_window_is_still_caught(self):
        self.monitor.poll_once()
        self.tick()
        self.tick()
        # fill timestamped 3 minutes ago shows up in the API only now
        self.hl.fills = [fill(tid=1, time=self.clock[0] - 3 * 60_000)]
        self.assertEqual(self.tick(), 1)

    def test_query_window_uses_overlap(self):
        self.monitor.poll_once()
        self.tick()
        self.assertEqual(self.hl.fill_queries[-1], NOW - OVERLAP_MS)

    def test_dust_conversion_is_silent_but_remembered(self):
        self.monitor.poll_once()
        self.hl.fills = [fill(coin="@5", dir="Spot Dust Conversion", tid=1, time=NOW + 1000)]
        self.assertEqual(self.tick(), 0)
        self.assertIn("1", self.monitor.state.seen_fills)

    def test_position_context_failure_does_not_block_notification(self):
        self.monitor.poll_once()
        self.hl.position = lambda coin: (_ for _ in ()).throw(HyperliquidError("x"))
        self.hl.fills = [fill(tid=1, time=NOW + 1000)]
        self.assertEqual(self.tick(), 1)

    def test_old_state_is_pruned_but_open_orders_are_kept(self):
        self.hl.orders = [order(oid=1)]
        self.monitor.poll_once()
        self.tick(minutes=60 * 24 * 10)  # 10 days later, order still open
        self.assertIn("1", self.monitor.state.announced_orders)
        self.hl.orders = []
        self.hl.statuses[1] = ("filled", NOW)  # resolved -> no longer tracked -> its id can be forgotten
        self.tick()
        self.assertNotIn("1", self.monitor.state.announced_orders)

    def test_corrupt_state_file_falls_back_to_silent_baseline(self):
        self.path.write_text("{not json")
        m = self.make()
        self.hl.fills = [fill(tid=1, time=NOW - 1000)]
        self.assertEqual(m.poll_once(), 0)

    # ---- cancellations ----------------------------------------------------
    def test_cancelled_order_is_reported(self):
        self.hl.orders = [order(oid=7, coin="BTC", sz="0.01101", px="51000")]
        self.monitor.poll_once()  # baseline: the order is already open
        self.hl.orders = []
        self.hl.statuses[7] = ("canceled", NOW + 5_000)
        self.assertEqual(self.tick(), 1)
        self.assertIn("🚫 <b>Отменён ордер</b> · <b>BTC</b>", self.tg.sent[0])
        self.assertIn("0.01101 @ 51000", self.tg.sent[0])
        self.assertEqual(self.tick(), 0)  # reported once

    def test_cancelling_a_stop_loss_says_stop_loss(self):
        self.monitor.poll_once()
        t = NOW + 1000
        self.hl.orders = [order(oid=3, coin="BTC", side="A", sz="0.0", otype="Stop Market", isTrigger=True,
                                isPositionTpsl=True, reduceOnly=True, triggerPx="48000",
                                triggerCondition="Price below 48000", ts=t)]
        self.tick()
        self.assertIn("Стоп-лосс", self.tg.sent[0])
        self.hl.orders = []
        self.hl.statuses[3] = ("canceled", t + 5000)
        self.tick()
        self.assertIn("🚫 <b>Отменён стоп-лосс</b>", self.tg.sent[1])

    def test_filled_and_triggered_orders_are_silent(self):
        self.hl.orders = [order(oid=1), order(oid=2, otype="Stop Market", isTrigger=True, triggerPx="1")]
        self.monitor.poll_once()
        self.hl.orders = []
        self.hl.statuses.update({1: ("filled", NOW), 2: ("triggered", NOW)})
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.monitor.state.open_orders, {})

    def test_cancellations_of_one_coin_are_merged(self):
        self.hl.orders = [order(oid=i, coin="BTC", side="A", px=str(60000 + i), reduceOnly=True) for i in (1, 2, 3)] + [order(oid=9, coin="ETH")]
        self.monitor.poll_once()
        self.hl.orders = []
        self.hl.statuses.update({1: ("reduceOnlyCanceled", NOW + 1), 2: ("reduceOnlyCanceled", NOW + 2),
                                 3: ("reduceOnlyCanceled", NOW + 3), 9: ("canceled", NOW + 4)})
        self.assertEqual(self.tick(), 2)  # BTC ladder + the single ETH order
        texts = "\n".join(self.tg.sent)
        self.assertIn("Отменено ордеров: 3", texts)
        self.assertIn("Отменён ордер</b> · <b>ETH</b>", texts)

    def test_status_lookup_failure_is_retried(self):
        self.hl.orders = [order(oid=7)]
        self.monitor.poll_once()
        self.hl.orders = []
        self.hl.status_fail = True
        self.assertEqual(self.tick(), 0)
        self.hl.status_fail = False
        self.hl.statuses[7] = ("canceled", NOW + 1)
        self.assertEqual(self.tick(), 1)

    def test_unsettled_status_is_retried_then_dropped(self):
        self.hl.orders = [order(oid=7)]
        self.monitor.poll_once()
        self.hl.orders = []  # statuses has no entry -> unknownOid
        for _ in range(5):
            self.assertEqual(self.tick(), 0)
        self.assertEqual(self.monitor.state.open_orders, {})

    def test_late_status_is_picked_up(self):
        self.hl.orders = [order(oid=7)]
        self.monitor.poll_once()
        self.hl.orders = []
        self.assertEqual(self.tick(), 0)  # index has not caught up yet
        self.hl.statuses[7] = ("canceled", NOW + 1)
        self.assertEqual(self.tick(), 1)

    def test_cancellation_survives_telegram_outage_and_restart(self):
        self.hl.orders = [order(oid=7)]
        self.monitor.poll_once()
        self.hl.orders = []
        self.hl.statuses[7] = ("canceled", NOW + 1)
        self.tg.fail = True
        self.assertEqual(self.tick(), 0)
        self.tg.fail = False
        restarted = self.make()  # state is read back from disk
        self.clock[0] += 60_000
        self.assertEqual(restarted.poll_once(), 1)
        self.assertEqual(restarted.poll_once(), 0)

    def test_order_cancelled_while_the_bot_was_down_is_reported_after_restart(self):
        self.hl.orders = [order(oid=7)]
        self.monitor.poll_once()
        self.hl.orders = []
        self.hl.statuses[7] = ("canceled", NOW + 1)
        self.clock[0] += 3 * 3600_000
        self.assertEqual(self.make().poll_once(), 1)

    def test_state_file_from_the_previous_version_loads_and_tracks_quietly(self):
        import json

        self.hl.orders = [order(oid=7)]
        self.monitor.poll_once()
        raw = json.loads(self.path.read_text())
        del raw["open_orders"]  # what an older state.json looks like
        self.path.write_text(json.dumps(raw))
        m = self.make()
        self.clock[0] += 60_000
        self.assertEqual(m.poll_once(), 0)  # no spurious "new order", no lost state
        self.assertIn("7", m.state.open_orders)
        self.hl.orders = []
        self.hl.statuses[7] = ("canceled", NOW + 1)
        self.clock[0] += 60_000
        self.assertEqual(m.poll_once(), 1)

    # ---- take-profit / stop labelling ----------------------------------------
    def test_reduce_only_limit_on_profit_side_is_announced_as_take_profit_and_cancelled_as_one(self):
        self.monitor.poll_once()
        self.hl.positions["BTC"] = {"szi": "0.1", "entryPx": "50000.0"}
        self.hl.orders = [order(oid=4, coin="BTC", side="A", sz="0.05", px="55000", reduceOnly=True, ts=NOW + 10)]
        self.tick()
        self.assertIn("🎯 <b>Тейк-профит (лимитный)</b>", self.tg.sent[0])
        self.hl.positions.clear()  # position closed -> entry price is gone, the stored label must still be used
        self.hl.orders = []
        self.hl.statuses[4] = ("reduceOnlyCanceled", NOW + 99)
        self.tick()
        self.assertIn("Отменён тейк-профит (лимитный)", self.tg.sent[1])
        self.assertIn("позиция закрыта", self.tg.sent[1])

    def test_announcing_an_order_never_fails_because_position_lookup_failed(self):
        self.monitor.poll_once()
        self.hl.position = lambda coin: (_ for _ in ()).throw(HyperliquidError("x"))
        self.hl.orders = [order(oid=4, side="A", px="55000", reduceOnly=True, ts=NOW + 10)]
        self.assertEqual(self.tick(), 1)
        self.assertIn("Лимитный ордер на закрытие", self.tg.sent[0])


if __name__ == "__main__":
    unittest.main()
