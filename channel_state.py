"""READ-ONLY look at the real channel before going live: pinned messages and the
latest posts, plus the DB ids that still point at the moderator chat.
    .venv/bin/python channel_state.py
Uses a copy of the reader session; sends and changes nothing."""
import asyncio
import shutil
import sqlite3

from telethon import TelegramClient
from telethon.tl.types import InputMessagesFilterPinned

import config


async def main() -> None:
    shutil.copyfile("kld_reader_session.session", "kld_state.session")
    client = TelegramClient("kld_state", config.API_ID, config.API_HASH, proxy=config.telethon_proxy())
    await client.start()
    ch = config.PUBLISH_CHANNEL if not config.DRY_RUN else config.CHANNEL_URL.replace("https://t.me/", "@")
    ent = await client.get_entity(ch)
    print("канал:", getattr(ent, "title", ch), "| DRY_RUN:", config.DRY_RUN)
    pinned = await client.get_messages(ent, limit=10, filter=InputMessagesFilterPinned)
    print("закреплённых:", len(pinned))
    for m in pinned:
        print("  pin", m.id, (m.date.isoformat() if m.date else ""), "|", (m.message or "")[:70].replace("\n", " "))
    last = await client.get_messages(ent, limit=8)
    print("последние сообщения:")
    for m in last:
        print("  ", m.id, m.date.strftime("%Y-%m-%d %H:%M"), "|", (m.message or "[медиа]")[:60].replace("\n", " "))
    await client.disconnect()

    c = sqlite3.connect(str(config.DB_PATH))
    print("--- id в БД, оставшиеся от проверочного режима ---")
    for k, v in c.execute("SELECT key, substr(value,1,30) FROM meta WHERE key LIKE '%msg_id%' OR key LIKE 'last_snapshot%'"):
        print("  meta", k, "=", v)
    print("  posted:", c.execute("SELECT id, post_msg_id FROM events WHERE status='posted'").fetchall())
    try:
        print("  dvizhi:", c.execute("SELECT COUNT(*), SUM(channel_msg_id IS NOT NULL) FROM dvizhi").fetchone())
    except sqlite3.Error as e:
        print("  dvizhi: нет таблицы", e)


asyncio.run(main())
