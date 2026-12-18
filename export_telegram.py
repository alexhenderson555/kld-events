"""
Read-only Telegram exporter for the "Куда сходить в Калининграде" research.

Runs on YOUR machine with YOUR api credentials. Nothing is sent anywhere:
it just dumps a list of all your dialogs (channels/chats/groups) and the
recent message history of each into local JSON files, so you can hand the
text to Claude for analysis without ever sharing your account.

Setup:
    1. Get api_id / api_hash at https://my.telegram.org  -> API development tools
    2. pip install telethon
    3. set two env vars (PowerShell):
         $env:TG_API_ID="123456"; $env:TG_API_HASH="abc...def"
    4. python export_telegram.py

Output (in ./export/):
    dialogs.json        - one row per channel/chat you're in (name, type, id, unread, ...)
    messages/<id>.json  - last N messages of each dialog (text + date + views)

It uses a takeout session (Telegram's official "export my data" mode) so you
won't hit aggressive flood limits. Read-only: it never posts, deletes or marks
anything as read.
"""

import asyncio
import json
import os
import re
from pathlib import Path

from telethon import TelegramClient
from telethon.tl import types

API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]


def _proxy():
    p = os.environ.get("TG_PROXY", "").strip()
    m = re.match(r"(socks5|socks4|http)://([^:/]+):(\d+)", p)
    return (m.group(1), m.group(2), int(m.group(3))) if m else None

# How many recent messages to pull per dialog. 200 is plenty to see what a
# channel actually posts; bump for the few that matter most.
MESSAGES_PER_DIALOG = 200

OUT = Path(__file__).parent / "export"
MSG_DIR = OUT / "messages"


def dialog_type(entity) -> str:
    if isinstance(entity, types.User):
        return "user"
    if isinstance(entity, types.Chat):
        return "group"
    if isinstance(entity, types.Channel):
        return "channel" if entity.broadcast else "supergroup"
    return type(entity).__name__


async def main() -> None:
    MSG_DIR.mkdir(parents=True, exist_ok=True)
    client = TelegramClient("kld_export_session", API_ID, API_HASH, proxy=_proxy())
    await client.start()  # prompts for phone + login code the first time

    dialogs_meta = []

    # takeout = official read-only export mode, gentler flood limits
    async with client.takeout(users=True, chats=True, megagroups=True,
                              channels=True, files=False) as takeout:
        async for dialog in client.iter_dialogs():
            ent = dialog.entity
            dtype = dialog_type(ent)

            # skip 1:1 private conversations with people (privacy + noise);
            # we only care about public/community surfaces
            if dtype == "user":
                continue

            meta = {
                "id": dialog.id,
                "name": dialog.name,
                "type": dtype,
                "username": getattr(ent, "username", None),
                "participants": getattr(ent, "participants_count", None),
                "unread": dialog.unread_count,
            }
            dialogs_meta.append(meta)

            messages = []
            try:
                async for msg in takeout.iter_messages(
                    dialog.id, limit=MESSAGES_PER_DIALOG
                ):
                    if not msg.message:
                        continue
                    messages.append({
                        "date": msg.date.isoformat() if msg.date else None,
                        "text": msg.message,
                        "views": getattr(msg, "views", None),
                    })
            except Exception as e:  # channel that forbids export, etc.
                meta["export_error"] = str(e)

            (MSG_DIR / f"{dialog.id}.json").write_text(
                json.dumps(messages, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"  {dtype:10} {dialog.name!r:40} -> {len(messages)} msgs")

    (OUT / "dialogs.json").write_text(
        json.dumps(dialogs_meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\nDone. {len(dialogs_meta)} dialogs -> {OUT}")


if __name__ == "__main__":
    asyncio.run(main())
