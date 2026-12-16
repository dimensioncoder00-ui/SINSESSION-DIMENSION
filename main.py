from __future__ import annotations

import asyncio
import logging
import os
from logging.handlers import RotatingFileHandler
import signal
from datetime import datetime
from pathlib import Path

from .bot import IST, SessionManagerBot
from .config import load_config


class ISTFormatter(logging.Formatter):
    converter = staticmethod(lambda timestamp: datetime.fromtimestamp(timestamp, IST).timetuple())


async def _main() -> None:
    config = load_config()
    bot = SessionManagerBot(config)
    loop = asyncio.get_running_loop()
    if os.name != "nt":
        for signame in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signame, setattr, bot, "running", False)
    username = await bot.start()
    logging.getLogger(__name__).info("Session manager started as @%s", username)
    # start() has already completed setup; keep the polling loop here to avoid a second start.
    last_expiry = 0.0
    try:
        while bot.running:
            if loop.time() - last_expiry > 60:
                await bot._expire_access(); last_expiry = loop.time()
            try:
                updates = await bot.api.call("getUpdates", {"offset": bot.offset, "timeout": 45,
                    "allowed_updates": ["message", "callback_query"]})
                for update in updates or []:
                    bot.offset = max(bot.offset, int(update.get("update_id", 0)) + 1)
                    bot.dispatch(update)
            except Exception:
                logging.getLogger(__name__).exception("Polling failed")
                await asyncio.sleep(3)
    finally:
        await bot.close()


if __name__ == "__main__":
    log_path = Path(__file__).resolve().parent / "data" / "sessionbot.log"
    log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    log_path.touch(mode=0o600, exist_ok=True); log_path.chmod(0o600)
    formatter = ISTFormatter("%(asctime)s IST %(levelname)s %(name)s: %(message)s", datefmt="%d %b %Y, %I:%M:%S %p")
    file_handler = RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler(); stream_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[stream_handler, file_handler])
    # httpx logs complete request URLs; Telegram Bot API URLs contain the token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telethon").setLevel(logging.WARNING)
    asyncio.run(_main())
