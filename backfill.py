"""
One-off backfill + account audit (read-only). Uses a COPY of the reader session
(so it doesn't fight the running service), reads recent posts from every source
(public AND private — your account is a member), and:
  1) AUDIT: lists dialogs you're in that are NOT yet in sources.json
  2) HARVEST: upcoming events (date >= CUTOFF) already announced in the sources

Prints results; changes nothing. Run on the server.
"""

import asyncio
import shutil
from datetime import date

from telethon import TelegramClient

from config import API_ID, API_HASH, telethon_proxy, load_sources
from normalizer import normalize
from reader import _looks_like_event

CUTOFF = "2026-07-08"
PER_SOURCE = 12
MAX_LLM = 110


async def main() -> None:
    shutil.copyfile("kld_reader_session.session", "kld_backfill.session")
    client = TelegramClient("kld_backfill", API_ID, API_HASH, proxy=telethon_proxy())
    await client.start()

    have = {s.lower() for s in load_sources()}

    print("=== AUDIT: твои диалоги, которых НЕТ в sources.json ===")
    pub_new, priv = [], []
    async for d in client.iter_dialogs():
        ent = d.entity
        if ent.__class__.__name__ == "User":
            continue
        uname = getattr(ent, "username", None)
        title = (getattr(ent, "title", "") or "")[:44]
        if uname:
            if f"@{uname}".lower() not in have:
                pub_new.append(f"@{uname:24} {title}")
        else:
            priv.append(f"[{d.id}] {title}")
    print(f"-- публичные не в базе ({len(pub_new)}):")
    for x in pub_new:
        print("  ", x)
    print(f"-- приватные (без @, цепляются по id) ({len(priv)}):")
    for x in priv:
        print("  ", x)

    print(f"\n=== HARVEST: события с {CUTOFF} уже в источниках ===")
    n = 0
    found = []
    for s in load_sources():
        try:
            async for m in client.iter_messages(s, limit=PER_SOURCE):
                t = m.message or ""
                if len(t) < 15 or not _looks_like_event(t):
                    continue
                if n >= MAX_LLM:
                    break
                n += 1
                pd = m.date.date() if m.date else date.today()
                ev = await normalize(t, source=str(s), post_date=pd)
                if ev and ev.get("date") and ev["date"] >= CUTOFF:
                    found.append((ev["date"], ev.get("time") or "—", ev.get("category") or "?",
                                  ev["title"][:46], (ev.get("place") or "")[:26], str(s)))
        except Exception as e:
            print(f"  skip {s}: {type(e).__name__}")
        if n >= MAX_LLM:
            print("  (достигнут лимит LLM-вызовов)")
            break
    found.sort()
    print(f"\n--- НАЙДЕНО СОБЫТИЙ с {CUTOFF}: {len(found)} (LLM-вызовов: {n}) ---")
    for d, tm, cat, title, place, src in found:
        print(f"{d} {tm:>5} [{cat}] {title} @ {place} ({src})")

    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
