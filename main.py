"""
Entry point: runs the reader (user account) and the writer (bot) together in
one asyncio loop, wired by an in-memory queue of pending event ids.

First run of each will ask for login:
  - reader: your phone number + the code Telegram sends you
  - bot: authenticates silently with TG_BOT_TOKEN

    python main.py
"""

import asyncio

import db
import reader
import moderator
from config import BOT_TOKEN


async def _watch_connection(client, name: str) -> None:
    await client.run_until_disconnected()
    raise ConnectionError(f"Telegram {name} disconnected")


async def main() -> None:
    db.init()
    # Start web API immediately
    try:
        import api
        from aiohttp import web
        app = api.init_app()
        runner = web.AppRunner(app)
        await runner.setup()
        # loopback only: put nginx/Caddy with TLS in front if it must be public
        site = web.TCPSite(runner, '127.0.0.1', 8080)
        await site.start()
        print("[main] web API listening on 127.0.0.1:8080")
    except Exception as e:
        print(f"[main] failed to start web API: {e}")

    pending: asyncio.Queue = asyncio.Queue()

    reader_client = reader.build(pending)
    bot_client = moderator.build(pending, reader_client)

    await reader_client.start()                 # prompts for phone + code (once)
    await bot_client.start(bot_token=BOT_TOKEN)  # silent

    # resolve source handles once (drops dead/invalid ones cleanly)
    await reader_client._resolve_sources()

    # re-card any pending events whose card wasn't sent (e.g. a restart hit
    # between insert and card) so nothing is silently stuck in the queue
    for ev in db.list_uncarded():
        await pending.put(ev["id"])

    print("[main] reader + bot up. Listening for events…")
    # tell the moderator about every (re)start: a crash loop or a surprise reboot
    # is otherwise invisible. Throttled so a deploy day is not a flood.
    try:
        from datetime import datetime, timezone, timedelta
        from config import MOD_CHAT, DRY_RUN
        last = db.get_meta("last_start_notice")
        if not last or datetime.now(timezone.utc) - datetime.fromisoformat(last) > timedelta(minutes=10):
            await bot_client.send_message(
                MOD_CHAT, f"🔄 Бот запущен ({'проверочный режим DRY_RUN' if DRY_RUN else 'боевой режим'}).")
        db.set_meta("last_start_notice", datetime.now(timezone.utc).isoformat())
    except Exception as e:
        print(f"[main] start notice failed: {e}")
    worker_coros = [w() for w in bot_client._workers]

    await asyncio.gather(
        *worker_coros,
        reader_client._join_worker(),        # gradually subscribe to remaining sources
        reader_client._views_worker(),       # refresh view/forward counts hourly
        _watch_connection(reader_client, "reader"),
        _watch_connection(bot_client, "bot"),
    )


if __name__ == "__main__":
    asyncio.run(main())
