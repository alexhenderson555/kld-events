"""
Exhaustive source collector — run once (after the reader account is logged in)
to gather EVERY possible source, then eyeball the result and move good ones
into sources.json / venues.json.

Four passes (all safe, gentle, and crash-tolerant — partial results are always
saved):
  1. Dialogs      — every channel/chat you're in.
  2. Message mining — scans messages in your dialogs and extracts @mentions,
     t.me links, Instagram links, and channels reposts were forwarded from.
     (This is how you find venues you're NOT subscribed to but that get
     mentioned all the time.)
  3. Resolve      — turns discovered @handles into real channels/chats (title,
     size), dropping users/bots, capped to stay under flood limits.
  4. Global search — broad Telegram search across city + topic queries.

Run when main.py is NOT running (they share the session file):

    python discover.py

Tune via env: DISCOVER_MSG_PER_DIALOG (default 400), DISCOVER_MAX_RESOLVE (200),
DISCOVER_GLOBAL_CAP (12000 total messages scanned).
"""

import asyncio
import json
import os
import re

from telethon import TelegramClient
from telethon.tl.functions.contacts import SearchRequest
from telethon.tl.types import Channel, Chat, User

from config import (API_ID, API_HASH, BASE, CITY, CITY_ALIASES,
                    load_sources, telethon_proxy)

MSG_PER_DIALOG = int(os.environ.get("DISCOVER_MSG_PER_DIALOG", "400"))
MAX_RESOLVE = int(os.environ.get("DISCOVER_MAX_RESOLVE", "200"))
GLOBAL_MSG_CAP = int(os.environ.get("DISCOVER_GLOBAL_CAP", "12000"))

_TOPICS = [
    "афиша", "события", "движ", "бар", "клуб", "антикафе", "настолки",
    "игротека", "квиз", "разговорный клуб", "шахматы", "киноклуб",
    "выезды", "поход", "тусовки", "стендап", "лекции", "маркет", "фестиваль",
]
QUERIES = CITY_ALIASES + [f"{CITY} {t}" for t in _TOPICS]

_alias_pat = "|".join(re.escape(a.lower()) for a in CITY_ALIASES)
RELEVANT = re.compile(
    _alias_pat + r"|афиш|событ|тусов|движ|бар|клуб|антикафе|настол|игротек|"
    r"квиз|шахмат|киноклуб|выезд|поход|вечеринк|стендап|лекци|маркет|фестива",
    re.IGNORECASE,
)

# @username (TG rules: start letter, 5-32 chars total)
_MENTION = re.compile(r"(?<![\w@])@([A-Za-z][A-Za-z0-9_]{4,31})")
_TME = re.compile(r"t\.me/([A-Za-z][A-Za-z0-9_]{4,31})")
_INSTA = re.compile(r"(?:instagram\.com|instagr\.am)/([A-Za-z0-9_.]{2,30})")
# obvious noise to drop from mentions
_SKIP = {"gmail", "yandex", "mail", "bot", "telegram", "youtube", "tiktok"}


def _hidden_urls(msg) -> list:
    """URLs that aren't in the plain text: hyperlinked words (entities) and
    inline URL buttons under the post."""
    urls = []
    for ent in (getattr(msg, "entities", None) or []):
        u = getattr(ent, "url", None)  # MessageEntityTextUrl
        if u:
            urls.append(u)
    rm = getattr(msg, "reply_markup", None)
    for row in (getattr(rm, "rows", None) or []):
        for btn in getattr(row, "buttons", []):
            u = getattr(btn, "url", None)  # KeyboardButtonUrl
            if u:
                urls.append(u)
    return urls


def _entry(ent, via: str) -> dict | None:
    username = getattr(ent, "username", None)
    if not username:
        return None
    kind = "channel" if getattr(ent, "broadcast", False) else "chat"
    return {
        "username": f"@{username}", "title": getattr(ent, "title", ""),
        "kind": kind, "participants": getattr(ent, "participants_count", None),
        "via": via,
    }


async def main() -> None:
    client = TelegramClient("kld_reader_session", API_ID, API_HASH,
                            proxy=telethon_proxy())
    await client.start()

    already = {s.lower() for s in load_sources() if isinstance(s, str)}
    found: dict[str, dict] = {}         # @handle -> entry (resolved)
    mentions: set[str] = set()          # raw @handles seen in messages
    tme: set[str] = set()               # t.me/xxx handles
    insta: set[str] = set()             # instagram handles (for venues.json)
    scanned = 0

    out = BASE / "discovered_sources.json"

    def save():
        payload = {
            "channels_and_chats": sorted(found.values(),
                                         key=lambda x: (x["kind"], x["username"])),
            "instagram_of_venues": sorted(f"https://instagram.com/{h}" for h in insta),
            "unresolved_mentions": sorted(f"@{m}" for m in mentions
                                          if f"@{m}".lower() not in found),
        }
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    try:
        # ---- pass 1 + 2: dialogs and their messages ----
        print("— Прохожу диалоги и сканирую сообщения —")
        async for dialog in client.iter_dialogs():
            ent = dialog.entity
            if isinstance(ent, User):
                continue  # skip 1:1 people
            # add the dialog itself if relevant
            if RELEVANT.search(dialog.name or ""):
                e = _entry(ent, "подписка")
                if e and e["username"].lower() not in already:
                    found[e["username"].lower()] = e

            if scanned >= GLOBAL_MSG_CAP:
                continue
            try:
                async for msg in client.iter_messages(ent, limit=MSG_PER_DIALOG):
                    scanned += 1
                    # forwarded-from channel = a first-hand source
                    fwd = getattr(msg, "forward", None)
                    if fwd and getattr(fwd, "chat", None):
                        e = _entry(fwd.chat, f"репост в {dialog.name}")
                        if e and e["username"].lower() not in already:
                            found.setdefault(e["username"].lower(), e)
                    t = msg.message or ""
                    # include URLs hidden behind hyperlinked words and in buttons —
                    # venues very often link their channel/insta that way
                    blob = t + "\n" + "\n".join(_hidden_urls(msg))
                    if not blob.strip():
                        continue
                    for m in _MENTION.findall(t):  # @mentions live in visible text
                        if m.lower() not in _SKIP:
                            mentions.add(m)
                    for h in _TME.findall(blob):   # t.me both visible and hidden
                        if h.lower() not in _SKIP:
                            mentions.add(h)
                    for h in _INSTA.findall(blob):
                        insta.add(h.strip("."))
                    if scanned >= GLOBAL_MSG_CAP:
                        break
            except Exception as e:
                print(f"  (пропустил {dialog.name}: {e})")
            await asyncio.sleep(0.3)
        print(f"  просканировано сообщений: {scanned}; сырых упоминаний: {len(mentions)}")
        save()

        # ---- pass 3: resolve discovered handles into real channels/chats ----
        print(f"— Проверяю упоминания (до {MAX_RESOLVE}) —")
        to_resolve = [m for m in mentions if f"@{m}".lower() not in already
                      and f"@{m}".lower() not in found][:MAX_RESOLVE]
        for i, handle in enumerate(to_resolve, 1):
            try:
                ent = await client.get_entity(handle)
            except Exception:
                continue
            if isinstance(ent, (Channel, Chat)) and not isinstance(ent, User):
                e = _entry(ent, "упоминание в чатах")
                if e:
                    found[e["username"].lower()] = e
                    mentions.discard(handle)
            await asyncio.sleep(0.6)
            if i % 25 == 0:
                print(f"  проверено {i}/{len(to_resolve)}")
                save()
        save()

        # ---- pass 4: global search ----
        print("— Глобальный поиск TG —")
        for q in QUERIES:
            try:
                res = await client(SearchRequest(q=q, limit=30))
            except Exception as e:
                print(f"  (поиск '{q}' не удался: {e})")
                continue
            for ent in list(res.chats):
                if not RELEVANT.search(getattr(ent, "title", "") or ""):
                    continue
                e = _entry(ent, f"поиск: {q}")
                if e and e["username"].lower() not in already:
                    found.setdefault(e["username"].lower(), e)
            await asyncio.sleep(1)
        save()

    finally:
        save()
        n = len(found)
        print(f"\n{n} каналов/чатов + {len(insta)} инста-ссылок -> {out}")
        print("Проверь список и перенеси нужное в sources.json / venues.json.")


if __name__ == "__main__":
    asyncio.run(main())
