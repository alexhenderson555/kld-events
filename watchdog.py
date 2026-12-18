#!/usr/bin/env python3
"""Outside watchdog for the kld-events bot. Runs as its own process every few
minutes (systemd timer), so it still speaks when the bot itself is dead or hung,
which in-process alerts cannot do. Standard library only. Alerts go to the
moderator chat through the Bot API.

    python3 watchdog.py          check, alert on problems, say when they clear
    python3 watchdog.py --dry    only print what it would report
    python3 watchdog.py --hello  send one test message
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

APP = Path("/opt/kld-events")
STATE = Path("/var/lib/kld-watchdog/state.json")
REPEAT_AFTER = 6 * 3600          # repeat an unresolved alert every 6 hours
TZ_OFFSET = 2                    # Kaliningrad, no DST


def env(key: str) -> str:
    for line in (APP / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip("'\"")
    return ""


def meta(key: str) -> str | None:
    con = sqlite3.connect(f"file:{APP / 'events.db'}?mode=ro", uri=True, timeout=10)
    try:
        row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def age_min(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 60
    except ValueError:
        return None


def checks() -> dict:
    """key -> problem text (only for checks that currently fail)."""
    bad = {}
    active = subprocess.run(["systemctl", "is-active", "kld-events"], capture_output=True, text=True).stdout.strip()
    if active != "active":
        bad["service"] = f"сервис kld-events не работает (статус: {active or 'неизвестно'})"
        return bad                                   # the rest is meaningless while it is down
    tick = age_min(meta("scheduler_tick_at"))
    if tick is not None and tick > 10:
        bad["scheduler"] = f"бот завис: планировщик не отвечает уже {tick:.0f} мин"
    local_hour = (datetime.now(timezone.utc).hour + TZ_OFFSET) % 24
    reader = age_min(meta("last_reader_msg_at"))
    if reader is not None and reader > 6 * 60 and 9 <= local_hour < 23:
        bad["reader"] = f"reader молчит {reader/60:.0f} ч: сессия Telegram, скорее всего, мертва"
    free = shutil.disk_usage("/")
    if free.free / free.total < 0.10:
        bad["disk"] = f"на диске осталось {free.free / free.total:.0%}"
    backups = sorted(Path("/var/backups/kld-events").glob("events-*.db"))
    if not backups or time.time() - backups[-1].stat().st_mtime > 36 * 3600:
        bad["backup"] = "бэкап базы старше 36 часов или его нет"
    return bad


def send(text: str) -> None:
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{env('TG_BOT_TOKEN')}/sendMessage",
        data=json.dumps({"chat_id": env("TG_MOD_CHAT"), "text": text}).encode(),
        headers={"content-type": "application/json"})
    urllib.request.urlopen(req, timeout=30).read()


def main() -> None:
    if "--hello" in sys.argv:
        send("🛡 Сторож установлен: проверяет бота каждые 5 минут отдельным процессом и напишет сюда, "
             "если сервис упадёт, зависнет планировщик, замолчит reader, закончится диск или пропадёт бэкап.")
        return
    bad = checks()
    if "--dry" in sys.argv:
        print("проблемы:", bad or "нет")
        return
    state = {}
    if STATE.exists():
        state = json.loads(STATE.read_text())
    now = time.time()
    for key, text in bad.items():
        if now - state.get(key, 0) > REPEAT_AFTER:
            send(f"🔴 {text}")
            state[key] = now
    for key in [k for k in state if k not in bad]:
        send(f"🟢 Снова в порядке: {key}")
        del state[key]
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state))


main()
