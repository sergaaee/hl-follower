import json
import threading
import unittest
import urllib.error
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

from hl_follower.config import ConfigError, load_config, load_dotenv
from hl_follower.hyperliquid import FILLS_PAGE_LIMIT, HyperliquidClient, HyperliquidError, coin_dex, is_spot_coin
from hl_follower.telegram import TelegramError, TelegramNotifier
from tests.helpers import fill, order

SECRET = "123456:SECRET-TOKEN"


class FakeTelegramServer:
    """Local stand-in for api.telegram.org that records requests and replays scripted responses."""

    def __init__(self, responses):
        self.requests, self.responses = [], list(responses)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append((self.path, body))
                status, payload = outer.responses.pop(0) if outer.responses else (200, {"ok": True})
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class TelegramTests(unittest.TestCase):
    def notifier(self, server, thread=77, sleeps=None):
        return TelegramNotifier(SECRET, "-100500", thread, api_base=server.url, sleep=(sleeps.append if sleeps is not None else (lambda s: None)))

    def serve(self, *responses):
        s = FakeTelegramServer(responses)
        self.addCleanup(s.close)
        return s

    def test_payload_goes_to_the_thread(self):
        s = self.serve()
        self.notifier(s).send("<b>hi</b>")
        path, body = s.requests[0]
        self.assertEqual(path, f"/bot{SECRET}/sendMessage")
        self.assertEqual(body["chat_id"], "-100500")
        self.assertEqual(body["message_thread_id"], 77)
        self.assertEqual(body["parse_mode"], "HTML")
        self.assertEqual(body["text"], "<b>hi</b>")

    def test_no_thread_id_means_no_field(self):
        s = self.serve()
        self.notifier(s, thread=None).send("x")
        self.assertNotIn("message_thread_id", s.requests[0][1])

    def test_bad_thread_fails_fast_without_retries_and_without_leaking_token(self):
        s = self.serve((400, {"ok": False, "error_code": 400, "description": "Bad Request: message thread not found"}))
        with self.assertRaises(TelegramError) as cm:
            self.notifier(s).send("x")
        self.assertIn("message thread not found", str(cm.exception))
        self.assertNotIn(SECRET, str(cm.exception))
        self.assertEqual(len(s.requests), 1)

    def test_rate_limit_honours_retry_after(self):
        s = self.serve((429, {"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 7}}))
        sleeps = []
        self.notifier(s, sleeps=sleeps).send("x")
        self.assertEqual(len(s.requests), 2)
        self.assertEqual(sleeps, [8.0])

    def test_check_posts_nothing_to_the_chat(self):
        s = self.serve()
        s.responses = [(200, {"ok": True, "result": {"id": -100500, "title": "Degen Private", "type": "supergroup"}})]
        self.assertEqual(self.notifier(s).check(), "Degen Private")
        path, body = s.requests[0]
        self.assertEqual(path, f"/bot{SECRET}/getChat")
        self.assertEqual(body, {"chat_id": "-100500"})

    def test_check_reports_a_bad_token(self):
        s = self.serve((401, {"ok": False, "error_code": 401, "description": "Unauthorized"}))
        with self.assertRaises(TelegramError) as cm:
            self.notifier(s).check()
        self.assertIn("Unauthorized", str(cm.exception))
        self.assertNotIn(SECRET, str(cm.exception))

    def test_server_errors_are_retried_then_raise(self):
        s = self.serve((502, {"ok": False}), (502, {"ok": False}), (502, {"ok": False}))
        with self.assertRaises(TelegramError):
            self.notifier(s).send("x")
        self.assertEqual(len(s.requests), 3)


class HyperliquidTests(unittest.TestCase):
    def test_children_are_flattened_and_deduplicated(self):
        child = order(oid=2, otype="Take Profit Market", isTrigger=True)
        parent = order(oid=1, children=[child])
        c = HyperliquidClient("0x1", transport=lambda p: [parent, child])
        self.assertEqual(sorted(o["oid"] for o in c.open_orders()), [1, 2])

    def test_open_orders_asks_for_all_dexes(self):
        seen = []
        c = HyperliquidClient("0xabc", transport=lambda p: seen.append(p) or [])
        c.open_orders()
        self.assertEqual(seen[0], {"type": "frontendOpenOrders", "user": "0xabc", "dex": "ALL_DEXS"})

    def test_fills_are_paginated_and_deduplicated(self):
        page1 = [fill(tid=i, time=1000 + i // 10) for i in range(FILLS_PAGE_LIMIT)]
        page2 = [page1[-1], fill(tid=99999, time=5000)]
        calls = []

        def transport(p):
            calls.append(p["startTime"])
            return page1 if len(calls) == 1 else page2

        out = HyperliquidClient("0x1", transport=transport).fills_since(0)
        self.assertEqual(len(out), FILLS_PAGE_LIMIT + 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], max(f["time"] for f in page1))
        self.assertEqual([f["time"] for f in out], sorted(f["time"] for f in out))

    def test_retries_then_succeeds(self):
        attempts = []

        def transport(p):
            attempts.append(1)
            if len(attempts) < 3:
                raise urllib.error.URLError("temporary")
            return []

        HyperliquidClient("0x1", transport=transport, sleep=lambda s: None).open_orders()
        self.assertEqual(len(attempts), 3)

    def test_gives_up_with_domain_error(self):
        def transport(p):
            raise TimeoutError("slow")

        with self.assertRaises(HyperliquidError):
            HyperliquidClient("0x1", transport=transport, sleep=lambda s: None).open_orders()

    def test_client_errors_are_not_retried(self):
        attempts = []

        def transport(p):
            attempts.append(1)
            raise urllib.error.HTTPError("u", 422, "bad", {}, None)

        with self.assertRaises(HyperliquidError):
            HyperliquidClient("0x1", transport=transport, sleep=lambda s: None).open_orders()
        self.assertEqual(len(attempts), 1)

    def test_position_lookup_uses_the_coins_dex(self):
        seen = []

        def transport(p):
            seen.append(p)
            return {"assetPositions": [{"position": {"coin": "xyz:CL", "szi": "-1"}}]}

        c = HyperliquidClient("0x1", transport=transport)
        self.assertEqual(c.position("xyz:CL")["szi"], "-1")
        self.assertEqual(seen[0]["dex"], "xyz")
        self.assertIsNone(c.position("xyz:GOLD"))

    def test_order_status(self):
        reply = {"status": "order", "order": {"order": {"oid": 5}, "status": "canceled", "statusTimestamp": 1796306939853}}
        c = HyperliquidClient("0xabc", transport=lambda p: reply if p == {"type": "orderStatus", "user": "0xabc", "oid": 5} else None)
        self.assertEqual(c.order_status(5), ("canceled", 1796306939853))

    def test_order_returns_the_original_order_whatever_its_status(self):
        o = {"oid": 5, "orderType": "Take Profit Market", "triggerCondition": "Triggered"}
        c = HyperliquidClient("0x1", transport=lambda p: {"status": "order", "order": {"order": o, "status": "filled", "statusTimestamp": 1}})
        self.assertEqual(c.order(5), o)
        self.assertIsNone(HyperliquidClient("0x1", transport=lambda p: {"status": "unknownOid"}).order(5))

    def test_order_status_of_an_unknown_order(self):
        c = HyperliquidClient("0x1", transport=lambda p: {"status": "unknownOid"})
        self.assertEqual(c.order_status(1), ("unknownOid", 0))

    def test_coin_helpers(self):
        self.assertEqual(coin_dex("xyz:AAPL"), "xyz")
        self.assertEqual(coin_dex("BTC"), "")
        self.assertTrue(is_spot_coin("PURR/USDC") and is_spot_coin("@107"))
        self.assertFalse(is_spot_coin("xyz:CL"))


class ConfigTests(unittest.TestCase):
    ENV = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "-100", "TELEGRAM_THREAD_ID": "12"}

    def test_defaults(self):
        c = load_config(self.ENV)
        self.assertEqual(c.wallet, "0xd87746a19d6fa2f4c6f87bcdc3e1c6ff00c103df")
        self.assertEqual((c.poll_interval, c.telegram_thread_id, c.timezone), (60.0, 12, "UTC"))

    def test_settle_seconds(self):
        self.assertEqual(load_config(self.ENV).settle_seconds, 10.0)
        self.assertEqual(load_config({**self.ENV, "SETTLE_SECONDS": "0"}).settle_seconds, 0.0)
        for bad in ("abc", "-1", "61"):
            with self.assertRaises(ConfigError):
                load_config({**self.ENV, "SETTLE_SECONDS": bad})

    def test_thread_is_optional(self):
        self.assertIsNone(load_config({**self.ENV, "TELEGRAM_THREAD_ID": ""}).telegram_thread_id)

    def test_validation(self):
        with self.assertRaises(ConfigError):
            load_config({})
        with self.assertRaises(ConfigError):
            load_config({**self.ENV, "TELEGRAM_THREAD_ID": "abc"})
        with self.assertRaises(ConfigError):
            load_config({**self.ENV, "HL_WALLET": "0x123"})
        with self.assertRaises(ConfigError):
            load_config({**self.ENV, "POLL_INTERVAL_SECONDS": "1"})
        load_config({}, require_telegram=False)  # dry-run needs no Telegram settings

    def test_dotenv(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            p = f"{d}/.env"
            Path(p).write_text('# c\nA_TEST_X=1\nexport B_TEST_X="two words"\nC_TEST_X=3 # note\nD_TEST_X=\nA_TEST_Y=file\n')
            os.environ["A_TEST_Y"] = "real"
            self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("A_TEST_X", "B_TEST_X", "C_TEST_X", "D_TEST_X", "A_TEST_Y")])
            self.assertTrue(load_dotenv(p))
            self.assertEqual(
                (os.environ["A_TEST_X"], os.environ["B_TEST_X"], os.environ["C_TEST_X"], os.environ["D_TEST_X"], os.environ["A_TEST_Y"]),
                ("1", "two words", "3", "", "real"),
            )
        self.assertFalse(load_dotenv("/nonexistent/.env"))


if __name__ == "__main__":
    unittest.main()
