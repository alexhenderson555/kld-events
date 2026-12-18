"""Why is this Telegram post not in the events? Dry run, nothing is written.
    .venv/bin/python why_missing.py https://t.me/channel/123
Looks it up in the DB, reads the post (reader session copy), then replays the intake:
looks-like-event gate, LLM extraction, intake gates, duplicate check."""
import asyncio
import re
import shutil
import sys
from datetime import timezone

from telethon import TelegramClient

import config
import db
from reader import _looks_like_event, intake_skip_reason, _find_duplicate, _CANCEL_RE
from normalizer import normalize_all
import telegraph

url = sys.argv[1]
m = re.match(r"https?://t\.me/(c/)?([^/]+)/(\d+)", url)
chan, mid = m.group(2), int(m.group(3))


async def main() -> None:
    with db.closing(db._conn()) as c:
        rows = [dict(r) for r in c.execute(
            "SELECT id,status,title,date,time,place,source,source_url FROM events "
            "WHERE lower(source_url) LIKE ?", (f"%{chan.lower()}/{mid}%",)).fetchall()]
    print("в базе по этой ссылке:", rows or "ничего")
    print("в sources.json:", [s for s in config.load_sources() if chan.lower() in str(s).lower()] or "нет")
    print("в блок-листе:", config.is_blocked_source(chan))
    shutil.copyfile("kld_reader_session.session", "kld_why.session")
    client = TelegramClient("kld_why", config.API_ID, config.API_HASH, proxy=config.telethon_proxy())
    await client.start()
    ent = await client.get_entity(int("-100" + chan) if m.group(1) else chan)
    msg = await client.get_messages(ent, ids=mid)
    await client.disconnect()
    if not msg or not msg.message:
        print("пост не найден или без текста (только медиа)")
        return
    text = msg.message
    print(f"--- текст поста ({len(text)} симв., {msg.date:%Y-%m-%d %H:%M}):\n{text[:700]}\n---")
    print("пройдёт фильтр «похоже на событие»:", _looks_like_event(text), "| длина >= 15:", len(text) >= 15)
    print("есть слова об отмене:", bool(_CANCEL_RE.search(text)))
    tg = telegraph.extract_urls(text, msg.entities)
    print("ссылки telegra.ph:", tg or "нет")
    blobs = [(await telegraph.fetch_text(u), u) for u in tg[:3]] if tg else [(text, url)]
    for blob, bu in blobs:
        if not blob:
            continue
        evs = await normalize_all(blob, chan, msg.date.astimezone(timezone.utc).date(), source_bio="")
        print(f"LLM выделил событий: {len(evs)}")
        for ev in evs:
            ev["source_url"] = bu
            dupe = _find_duplicate(ev)
            print(f"  «{ev.get('title')}» {ev.get('date')} {ev.get('time')} | место: {ev.get('place')} | "
                  f"категория: {ev.get('category')} | гранд: {ev.get('is_grand')} | в городе: {ev.get('in_city')}")
            print(f"  причина пропуска: {intake_skip_reason(ev)} | дубль: {('#' + str(dupe['id']) + ' ' + str(dupe['status'])) if dupe else 'нет'}")


asyncio.run(main())
