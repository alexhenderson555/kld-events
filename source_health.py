"""
One-off/periodic report: which sources have gone quiet or dead.

Run on the server: .venv/bin/python source_health.py
Doesn't touch the DB or post anything — read-only diagnostic, safe to run
anytime (e.g. monthly) to catch sources worth re-checking or removing.
"""

import asyncio
import shutil
from datetime import datetime, timezone

from telethon import TelegramClient
from telethon import errors as tg_errors

from config import API_ID, API_HASH, telethon_proxy, load_sources, source_chat, source_topic, source_label

STALE_DAYS = 21  # flag sources with no post in this long


async def main() -> None:
    shutil.copyfile("kld_reader_session.session", "kld_health.session")
    client = TelegramClient("kld_health", API_ID, API_HASH, proxy=telethon_proxy())
    await client.start()

    dead, stale, quiet_ok, healthy = [], [], [], []
    now = datetime.now(timezone.utc)

    for s in load_sources():
        chat, topic, label = source_chat(s), source_topic(s), source_label(s)
        try:
            last = None
            async for m in client.iter_messages(chat, limit=1, reply_to=topic):
                last = m
                break
            if last is None:
                quiet_ok.append((label, "нет сообщений вообще"))
                continue
            age_days = (now - last.date).days
            if age_days > STALE_DAYS:
                stale.append((label, age_days))
            else:
                healthy.append(label)
        except (tg_errors.UsernameNotOccupiedError, tg_errors.UsernameInvalidError,
                tg_errors.ChannelPrivateError, ValueError):
            dead.append(label)
        except Exception as e:
            dead.append(f"{label} ({type(e).__name__})")
        await asyncio.sleep(0.3)

    print(f"источников всего: {len(load_sources())}")
    print(f"живых (пост за последние {STALE_DAYS} дн.): {len(healthy)}")

    if stale:
        print(f"\n=== МОЛЧАТ дольше {STALE_DAYS} дней ({len(stale)}) — стоит перепроверить ===")
        for label, age in sorted(stale, key=lambda x: -x[1]):
            print(f"  {label} — последний пост {age} дн. назад")

    if quiet_ok:
        print(f"\n=== без единого сообщения в истории ({len(quiet_ok)}) ===")
        for label, reason in quiet_ok:
            print(f"  {label} — {reason}")

    if dead:
        print(f"\n=== НЕ РЕЗОЛВЯТСЯ — битые/удалённые хэндлы ({len(dead)}) ===")
        for label in dead:
            print(f"  {label}")

    if not stale and not dead and not quiet_ok:
        print("\nвсё в порядке — все источники активны")

    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
