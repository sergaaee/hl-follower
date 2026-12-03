import threading
import unittest

from hl_follower.__main__ import ALERT_AFTER_FAILURES, run_loop
from hl_follower.hyperliquid import HyperliquidError


class ScriptedMonitor:
    """poll_once() raises/returns according to a script, then stops the loop."""

    def __init__(self, script, stop):
        self.script, self.stop, self.calls = list(script), stop, 0

    def poll_once(self):
        self.calls += 1
        step = self.script.pop(0)
        if not self.script:
            self.stop.set()
        if isinstance(step, Exception):
            raise step
        return step


class Notifier:
    def __init__(self):
        self.sent = []

    def send(self, text):
        self.sent.append(text)


class RunLoopTests(unittest.TestCase):
    def run_script(self, script):
        stop, tg = threading.Event(), Notifier()
        m = ScriptedMonitor(script, stop)
        run_loop(m, tg, interval=0, stop=stop)
        return m, tg

    def test_alerts_once_after_repeated_failures_and_announces_recovery(self):
        err = HyperliquidError("down")
        m, tg = self.run_script([err] * (ALERT_AFTER_FAILURES + 3) + [0])
        alerts = [t for t in tg.sent if t.startswith("⚠️")]
        self.assertEqual(len(alerts), 1)  # not repeated on every failed cycle
        self.assertTrue(tg.sent[-1].startswith("✅"))

    def test_isolated_failures_do_not_alert(self):
        err = HyperliquidError("blip")
        _, tg = self.run_script([err, 0, err, 0, 0])
        self.assertEqual(tg.sent, [])

    def test_unexpected_exceptions_do_not_kill_the_loop(self):
        m, _ = self.run_script([RuntimeError("bug"), 0])
        self.assertEqual(m.calls, 2)


if __name__ == "__main__":
    unittest.main()
