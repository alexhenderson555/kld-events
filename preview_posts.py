"""Send a PREVIEW of how given events would look as channel posts to the moderator
chat (never to the channel, nothing is published, only the composed text is not stored).
    .venv/bin/python preview_posts.py "часть названия" "ещё часть" ...
Composes the text with the real composer, renders it with the real formatter and
sends it with the event's photo (when it has one) through a separate bot session."""
import asyncio
import os
import sys

from telethon import TelegramClient

import config
import db
import render
from composer import compose


async def main() -> None:
    client = TelegramClient("kld_preview_bot", config.API_ID, config.API_HASH, proxy=config.telethon_proxy())
    await client.start(bot_token=config.BOT_TOKEN)
    warm = "--warm" in sys.argv
    for part in [a for a in sys.argv[1:] if not a.startswith("--")]:
        with db.closing(db._conn()) as c:
            # SQLite lower() only folds ASCII, so match case-insensitively in Python
            row = next((r for r in c.execute(
                "SELECT * FROM events WHERE status IN ('pending','scheduled') ORDER BY id DESC").fetchall()
                if part.lower() in (r["title"] or "").lower()), None)
        if not row:
            print(f"не нашёл: {part!r}")
            continue
        ev = dict(row)
        ev["headline"], ev["body"] = await compose(ev, tone="warm" if warm else None)
        await client.send_message(config.MOD_CHAT, f"👀 Превью, {'ТЁПЛЫЙ вариант' if warm else 'обычный вариант'}: {ev['title'][:60]}")
        ev["headline"], ev["body"] = render.clean_text(ev["headline"]), render.clean_text(ev["body"])
        issues = render.lint(ev)
        post = render.fmt(ev)
        mp = ev.get("media_path")
        if issues:
            post += "\n\n⚠️ проверка: " + "; ".join(issues)
        if mp and os.path.exists(mp) and len(post) <= 1024:
            await client.send_file(config.MOD_CHAT, mp, caption=post, parse_mode="html")
        else:
            text = "👀 ПРЕВЬЮ" + ("" if not mp else " (фото есть, подпись длиннее 1024)") + "\n\n" + post
            if mp and os.path.exists(mp):
                await client.send_file(config.MOD_CHAT, mp)
            await client.send_message(config.MOD_CHAT, text, parse_mode="html", link_preview=False)
        print(f"#{ev['id']} {ev['title'][:40]!r}: photo={bool(mp and os.path.exists(mp))} len={len(post)} issues={issues}")
    await client.disconnect()


asyncio.run(main())
