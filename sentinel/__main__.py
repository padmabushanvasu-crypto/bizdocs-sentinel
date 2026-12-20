"""Entry point: python -m sentinel"""
from __future__ import annotations

import logging
import signal
import sys

from .bot import Sentinel
from .config import Config, ConfigError, redact
from .db import Store
from .telegram_api import TelegramAPI


class _Redact(logging.Filter):
    def __init__(self, secret: str):
        super().__init__()
        self.secret = secret

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(str(record.msg), self.secret)
        if record.args:
            record.args = tuple(redact(str(a), self.secret) for a in record.args)
        return True


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        cfg = Config.from_env()
    except ConfigError as e:
        logging.critical("%s", e)
        return 2
    logging.getLogger().handlers[0].addFilter(_Redact(cfg.bot_token))
    if cfg.github_token:
        logging.getLogger().handlers[0].addFilter(_Redact(cfg.github_token))

    stopping = {"flag": False}

    def _stop(*_):
        stopping["flag"] = True
        logging.info("Shutdown requested; finishing current step.")

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    store = Store(cfg.db_path)
    bot = Sentinel(cfg, store, TelegramAPI(cfg.bot_token, cfg.api_base))
    try:
        bot.run_forever(stop=lambda: stopping["flag"])
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
