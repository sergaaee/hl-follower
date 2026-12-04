from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

DEFAULT_WALLET = "0xD87746A19d6FA2f4C6F87bCDC3E1c6FF00c103Df"
_WALLET_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    wallet: str
    poll_interval: float
    settle_seconds: float
    timezone: str
    state_file: Path
    telegram_token: str | None
    telegram_chat_id: str | None
    telegram_thread_id: int | None


def load_dotenv(path: str | os.PathLike[str] = ".env") -> bool:
    """Minimal .env parser. Real environment variables win over the file."""
    p = Path(path)
    if not p.is_file():
        return False
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:  # inline comment on an unquoted value
            value = value.split(" #", 1)[0].rstrip()
        os.environ.setdefault(key, value)
    return True


def load_config(env: Mapping[str, str] | None = None, *, require_telegram: bool = True) -> Config:
    env = os.environ if env is None else env

    def get(name: str) -> str:
        return (env.get(name) or "").strip()

    wallet = get("HL_WALLET") or DEFAULT_WALLET
    if not _WALLET_RE.match(wallet):
        raise ConfigError(f"HL_WALLET: ожидается адрес вида 0x + 40 hex-символов, получено {wallet!r}")

    try:
        interval = float(get("POLL_INTERVAL_SECONDS") or 60)
    except ValueError:
        raise ConfigError("POLL_INTERVAL_SECONDS должно быть числом") from None
    if interval < 10:
        raise ConfigError("POLL_INTERVAL_SECONDS не может быть меньше 10 (лимиты API)")

    try:
        settle = float(get("SETTLE_SECONDS") or 10)
    except ValueError:
        raise ConfigError("SETTLE_SECONDS должно быть числом") from None
    if not 0 <= settle <= 60:
        raise ConfigError("SETTLE_SECONDS должно быть от 0 (не ждать) до 60")

    token = get("TELEGRAM_BOT_TOKEN") or None
    chat_id = get("TELEGRAM_CHAT_ID") or None
    thread_raw = get("TELEGRAM_THREAD_ID")
    thread_id: int | None = None
    if thread_raw:
        try:
            thread_id = int(thread_raw)
        except ValueError:
            raise ConfigError("TELEGRAM_THREAD_ID должен быть целым числом") from None

    if require_telegram:
        missing = [n for n, v in (("TELEGRAM_BOT_TOKEN", token), ("TELEGRAM_CHAT_ID", chat_id)) if not v]
        if missing:
            raise ConfigError(f"Не заданы переменные в .env: {', '.join(missing)}")

    return Config(
        wallet=wallet.lower(),
        poll_interval=interval,
        settle_seconds=settle,
        timezone=get("TIMEZONE") or "UTC",
        state_file=Path(get("STATE_FILE") or "state.json"),
        telegram_token=token,
        telegram_chat_id=chat_id,
        telegram_thread_id=thread_id,
    )
