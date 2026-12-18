"""Give photos to queued events that have none. The batch scan (catchup.py) used to
skip media entirely, so every event it found was stored without its picture.
For each upcoming pending/scheduled event without media_path: the photo of its
own source post, else the image of a linked telegra.ph article, else a photo of a
similar past occurrence, else the venue's channel avatar (same order as reader.py).
    .venv/bin/python fetch_media.py
Works on a COPY of the reader session so it cannot fight the running service."""
import asyncio
import re
import shutil

from telethon import TelegramClient

import config
import db
import reader
import telegraph


async def main() -> None:
    shutil.copyfile("kld_reader_session.session", "kld_media.session")
    client = TelegramClient("kld_media", config.API_ID, config.API_HASH, proxy=config.telethon_proxy())
    await client.start()
    config.MEDIA_DIR.mkdir(exist_ok=True)
    with db.closing(db._conn()) as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM events WHERE status IN ('pending','scheduled') "
            "AND (media_path IS NULL OR media_path = '') AND date >= date('now') ORDER BY date").fetchall()]
    print(f"событий без фото: {len(rows)}")
    stats = {"своё фото": 0, "telegra.ph": 0, "похожее": 0, "аватар места": 0, "нет": 0}
    for ev in rows:
        path, kind = None, None
        su = ev.get("source_url") or ""
        if "telegra.ph/" in su:
            path = await telegraph.download_image(su, config.MEDIA_DIR)
            kind = "telegra.ph" if path else None
        m = re.match(r"https://t\.me/(c/)?([^/]+)/(\d+)", su) if not path else None
        if m:
            try:
                ent = int("-100" + m.group(2)) if m.group(1) else m.group(2)
                msg = await client.get_messages(ent, ids=int(m.group(3)))
                if msg and msg.photo:
                    path, kind = await msg.download_media(file=str(config.MEDIA_DIR)), "своё фото"
                elif msg and msg.message:
                    t = re.search(r"https?://telegra\.ph/\S+", msg.message)
                    if t:
                        path = await telegraph.download_image(t.group(0).rstrip(").,"), config.MEDIA_DIR)
                        kind = "telegra.ph" if path else None
            except Exception as e:
                print(f"  #{ev['id']}: {type(e).__name__}: {str(e)[:70]}")
        if not path:
            path = reader._find_photo_for(ev)
            kind = "похожее" if path else None
        if not path:
            path = await reader._venue_avatar_path(client, ev.get("place"))
            kind = "аватар места" if path else None
        if path:
            db.update_event(ev["id"], media_path=str(path))
            stats[kind] += 1
        else:
            stats["нет"] += 1
        await asyncio.sleep(0.4)
    await client.disconnect()
    print("итог:", stats)


asyncio.run(main())
