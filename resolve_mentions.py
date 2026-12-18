"""
Second pass: resolve the leftover `unresolved_mentions` from discover.py into
real channels/chats. discover.py caps how many it resolves inline; this finishes
the rest.

Gentle and crash-tolerant: sleeps between requests, handles FloodWait, saves as
it goes. New relevant finds land in new_sources.json for you to review and merge
into sources.json / venues.json.

Run when main.py is NOT running (shared session). Needs the reader logged in.

    python resolve_mentions.py
"""

import asyncio
import json

from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.tl.types import Channel, Chat, User

from config import API_ID, API_HASH, BASE, load_sources, telethon_proxy
from discover import RELEVANT, _entry, _SKIP

SRC = BASE / "discovered_sources.json"
NEW = BASE / "new_sources.json"
SLEEP = 0.7          # between resolves — polite pacing
MAX_FLOOD = 300      # if Telegram asks to wait longer than this, stop & save


async def main() -> None:
    data = json.loads(SRC.read_text(encoding="utf-8"))
    unresolved = [m.lstrip("@") for m in data.get("unresolved_mentions", [])]
    already = {e["username"].lower() for e in data.get("channels_and_chats", [])}
    already |= {s.lower() for s in load_sources() if isinstance(s, str)}

    client = TelegramClient("kld_reader_session", API_ID, API_HASH,
                            proxy=telethon_proxy())
    await client.start()

    added, leftover = [], []

    def save():
        data["channels_and_chats"] = data.get("channels_and_chats", []) + added
        data["unresolved_mentions"] = leftover
        SRC.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        NEW.write_text(json.dumps(added, ensure_ascii=False, indent=2), encoding="utf-8")

    total = len(unresolved)
    print(f"Резолвлю {total} упоминаний…")
    try:
        for i, handle in enumerate(unresolved, 1):
            h = handle.lower()
            if h in _SKIP or h.endswith("bot"):
                continue
            try:
                ent = await client.get_entity(handle)
            except FloodWaitError as e:
                if e.seconds > MAX_FLOOD:
                    print(f"FloodWait {e.seconds}s — останавливаюсь, сохраняю прогресс.")
                    leftover.extend("@" + x for x in unresolved[i - 1:])
                    break
                print(f"FloodWait {e.seconds}s, жду…")
                await asyncio.sleep(e.seconds + 1)
                leftover.append("@" + handle)
                continue
            except Exception:
                continue  # dead/invalid/private handle
            if isinstance(ent, (Channel, Chat)) and not isinstance(ent, User):
                e = _entry(ent, "упоминание (2-й проход)")
                if (e and RELEVANT.search(e["title"] or "")
                        and e["username"].lower() not in already):
                    added.append(e)
                    already.add(e["username"].lower())
                    print(f"  + {e['username']:26} {(e.get('title') or '')[:40]}")
            await asyncio.sleep(SLEEP)
            if i % 25 == 0:
                print(f"  …{i}/{total}, найдено релевантных: {len(added)}")
                save()
    finally:
        save()
        print(f"\nГотово: +{len(added)} релевантных каналов/чатов -> {NEW.name}")
        print("Проверь new_sources.json и перенеси нужное в sources.json / venues.json.")


if __name__ == "__main__":
    asyncio.run(main())
