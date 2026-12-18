"""Run the Discord bot.

    python -m app.bot

Needs DISCORD_BOT_TOKEN in backend/.env. Set DISCORD_GUILD_ID to a test
server's id while developing: commands sync there instantly. With
EMBEDDED_WORKER=true the reminder worker runs inside this process too, so
one command runs all of One Trip.
"""

import logging
import os
import sys
import threading

from ..database import init_db
from ..notify.settings import get_settings


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    token = os.getenv("DISCORD_BOT_TOKEN")
    if not token:
        sys.exit("DISCORD_BOT_TOKEN isn't set. Put the bot token from the Discord Developer Portal in backend/.env.")
    guild = os.getenv("DISCORD_GUILD_ID") or None

    init_db()

    from .client import OneTripBot  # imported here so `--help`-style failures above stay fast

    stop = threading.Event()
    if get_settings().embedded_worker:
        from ..worker import run_forever

        threading.Thread(target=run_forever, args=(stop,), name="reminder-worker", daemon=True).start()

    try:
        OneTripBot(guild_id=int(guild) if guild else None).run(token, log_handler=None)
    finally:
        stop.set()


if __name__ == "__main__":
    main()
