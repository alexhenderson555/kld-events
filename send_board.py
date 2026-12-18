"""Send the day board for a date to the MODERATOR chat only (a preview of exactly what
refresh_daily_board would publish) and print how many events it holds.
    .venv/bin/python send_board.py [YYYY-MM-DD]     (default: tomorrow, local time)"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone

from telethon import TelegramClient

import config
import db
import render
from moderator import _chunks_html


async def main() -> None:
    off = timedelta(hours=config.TZ_OFFSET_HOURS)
    if len(sys.argv) > 1 and sys.argv[1] == "week":
        text = render.digest_text()
        chunks = _chunks_html(text, limit=4090)
        n = len(db.upcoming(limit=500, days=config.DIGEST_DAYS))
        client = TelegramClient("kld_preview_bot", config.API_ID, config.API_HASH, proxy=config.telethon_proxy())
        await client.start(bot_token=config.BOT_TOKEN)
        await client.send_message(config.MOD_CHAT, f"👀 Превью афиши недели: {n} событий, {len(chunks)} сообщ.")
        for ch in chunks:
            await client.send_message(config.MOD_CHAT, ch, parse_mode="html", link_preview=False)
        await client.disconnect()
        print(f"неделя: {n} событий, сообщений {len(chunks)}, символов {len(text)}")
        return
    day = sys.argv[1] if len(sys.argv) > 1 else ((datetime.now(timezone.utc) + off).date() + timedelta(days=1)).isoformat()
    rows = db.full_plan_for_date(day)
    with db.closing(db._conn()) as c:
        total = c.execute("SELECT COUNT(*) FROM events WHERE date = ? AND status IN ('pending','scheduled','posted')",
                          (day,)).fetchone()[0]
        span = c.execute("SELECT COUNT(*) FROM events WHERE date < ? AND date_end >= ? "
                         "AND status IN ('pending','scheduled','posted')", (day, day)).fetchone()[0]
    chunks = _chunks_html(render.daily_board_text(rows, day), limit=4090)
    client = TelegramClient("kld_preview_bot", config.API_ID, config.API_HASH, proxy=config.telethon_proxy())
    await client.start(bot_token=config.BOT_TOKEN)
    await client.send_message(config.MOD_CHAT, f"👀 Превью афиши дня на {day}: {len(rows)} событий, {len(chunks)} сообщ.")
    for ch in chunks:
        await client.send_message(config.MOD_CHAT, ch, parse_mode="html", link_preview=False)
    await client.disconnect()
    print(f"{day}: на афише {len(rows)}, всего событий этой даты в очереди {total}, "
          f"многодневных, идущих в этот день ещё {span} (не на афише дня), сообщений {len(chunks)}")


asyncio.run(main())
