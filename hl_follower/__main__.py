from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time

from .config import ConfigError, load_config, load_dotenv
from .formatting import make_tz
from .hyperliquid import HyperliquidClient, HyperliquidError
from .monitor import Monitor, State, StateStore
from .telegram import ConsoleNotifier, TelegramError, TelegramNotifier

log = logging.getLogger("hl_follower")

ALERT_AFTER_FAILURES = 5  # consecutive failed polls before the chat is told the bot is blind


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="hl_follower", description="Hyperliquid wallet → Telegram notifier")
    p.add_argument("--env-file", default=".env", help="путь к .env (по умолчанию ./.env)")
    p.add_argument("--once", action="store_true", help="выполнить один цикл опроса и выйти (для cron)")
    p.add_argument("--dry-run", action="store_true", help="печатать сообщения в консоль, не отправлять в Telegram")
    p.add_argument(
        "--replay",
        type=float,
        metavar="HOURS",
        help="показать события кошелька за последние N часов (предпросмотр формата), "
        "не трогая сохранённое состояние, и выйти",
    )
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def run_loop(monitor: Monitor, notifier, interval: float, stop: threading.Event) -> None:
    failures = 0
    alerted = False
    next_run = time.monotonic()
    while not stop.is_set():
        try:
            monitor.poll_once()
            if alerted:
                _safe_send(notifier, "✅ Связь с Hyperliquid восстановлена, мониторинг продолжается")
                alerted = False
            failures = 0
        except Exception as exc:  # noqa: BLE001 - the loop must survive anything
            failures += 1
            log.error("Ошибка цикла опроса (%d подряд): %s", failures, exc, exc_info=not isinstance(exc, HyperliquidError))
            if failures >= ALERT_AFTER_FAILURES and not alerted:
                alerted = _safe_send(
                    notifier,
                    f"⚠️ Не могу получить данные Hyperliquid уже {failures} цикл(ов) подряд — "
                    "сделки в это время могут быть не замечены до восстановления.",
                )
        next_run += interval
        delay = next_run - time.monotonic()
        if delay < 0:  # we fell behind (long outage / sleep): don't fire a burst of catch-up polls
            next_run = time.monotonic()
            delay = 0
        stop.wait(delay)


def _safe_send(notifier, text: str) -> bool:
    try:
        notifier.send(text)
        return True
    except TelegramError as exc:
        log.error("Не отправлено в Telegram: %s", exc)
        return False


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    load_dotenv(args.env_file)
    try:
        cfg = load_config(require_telegram=not (args.dry_run or args.replay))
    except ConfigError as exc:
        log.error("%s (см. .env.example)", exc)
        return 2

    hl = HyperliquidClient(cfg.wallet)
    tz = make_tz(cfg.timezone)

    if args.dry_run or args.replay:
        notifier = ConsoleNotifier()
    else:
        notifier = TelegramNotifier(cfg.telegram_token, cfg.telegram_chat_id, cfg.telegram_thread_id)

    if args.replay:
        now = int(time.time() * 1000)
        state = State(initialized=True, last_poll_ms=now - int(args.replay * 3600 * 1000) + 10 * 60 * 1000)
        monitor = Monitor(hl, notifier, StateStore(None), tz, settle_seconds=0)  # history: nothing to wait for
        monitor.state = state  # in-memory only: the real state file is untouched
        n = monitor.poll_once()
        log.info("Показано событий: %d", n)
        return 0

    # --dry-run must never advance the real state file, otherwise a later real run would skip those events
    store = StateStore(None if args.dry_run else cfg.state_file)
    monitor = Monitor(hl, notifier, store, tz, settle_seconds=cfg.settle_seconds)

    if args.once:
        monitor.poll_once()
        return 0

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())

    log.info("Слежу за %s каждые %g с", cfg.wallet, cfg.poll_interval)
    try:  # nothing is posted to the chat on startup (it would reveal the wallet); this only checks access
        log.info("Telegram: чат «%s» доступен", notifier.check())
    except TelegramError as exc:
        log.error("Telegram: %s — проверьте TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в .env (бот продолжит попытки)", exc)
    run_loop(monitor, notifier, cfg.poll_interval, stop)
    log.info("Остановлено")
    return 0


if __name__ == "__main__":
    sys.exit(main())
