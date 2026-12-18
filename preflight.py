"""
Pre-launch check — run before discover.py / main.py to catch missing config
before it fails cryptically mid-run. Touches nothing external (no TG, no API).

    python preflight.py
"""

import json
import os
from pathlib import Path

BASE = Path(__file__).parent
try:
    from dotenv import load_dotenv
    load_dotenv(BASE / ".env")
except ImportError:
    pass

RESET, GREEN, RED, YEL = "\033[0m", "\033[32m", "\033[31m", "\033[33m"
ok_n = warn_n = bad_n = 0


def line(state, label, hint=""):
    global ok_n, warn_n, bad_n
    mark = {"ok": f"{GREEN}✓{RESET}", "warn": f"{YEL}⚠{RESET}", "bad": f"{RED}✗{RESET}"}[state]
    ok_n += state == "ok"
    warn_n += state == "warn"
    bad_n += state == "bad"
    print(f"  {mark} {label}" + (f"  — {hint}" if hint else ""))


def val(name):
    v = os.environ.get(name, "").strip()
    if not v or "ЗАПОЛНИ" in v:
        return None
    return v


print("— Зависимости —")
for mod in ("telethon", "anthropic", "pydantic", "dotenv"):
    try:
        __import__(mod)
        line("ok", mod)
    except ImportError:
        line("bad", mod, "pip install -r requirements.txt")

print("\n— Обязательные ключи (.env) —")
required = {
    "TG_API_ID": "с my.telegram.org",
    "TG_API_HASH": "с my.telegram.org",
    "TG_BOT_TOKEN": "у @BotFather",
    "TG_PUBLISH_CHANNEL": "@канал (бот — админ там)",
    "TG_MOD_CHAT": "твой user id (@userinfobot)",
}
for name, hint in required.items():
    line("ok" if val(name) else "bad", name, "" if val(name) else f"нужен: {hint}")
# LLM auth: either the real key (x-api-key) or a proxy Bearer token
if val("ANTHROPIC_AUTH_TOKEN") or val("ANTHROPIC_API_KEY"):
    line("ok", "ANTHROPIC ключ", "AUTH_TOKEN" if val("ANTHROPIC_AUTH_TOKEN") else "API_KEY")
else:
    line("bad", "ANTHROPIC ключ", "нужен ANTHROPIC_AUTH_TOKEN или ANTHROPIC_API_KEY")

print("\n— Сеть / прокси —")
proxy = os.environ.get("TG_PROXY", "").strip()
if proxy:
    line("ok", "TG_PROXY", proxy)
    if proxy.startswith("socks"):
        try:
            import python_socks  # noqa: F401
            line("ok", "python-socks", "для SOCKS-прокси")
        except ImportError:
            line("bad", "python-socks", 'pip install "python-socks[asyncio]"')
else:
    line("warn", "TG_PROXY",
         "пусто — в РФ Telethon не достучится; локальный VPN: socks5://127.0.0.1:PORT")

print("\n— Опционально —")
line("ok" if val("TG_CHAT") else "warn", "TG_CHAT",
     "" if val("TG_CHAT") else "пусто — «Пойду» считает без веток движей")
line("ok", "TG_CITY", os.environ.get("TG_CITY", "Калининград"))

print("\n— Данные —")
for fname, required_file in (("sources.json", True), ("venues.json", False)):
    p = BASE / fname
    if not p.exists():
        line("bad" if required_file else "warn", fname,
             "нет файла" + ("" if required_file else " (можно позже)"))
        continue
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        n = len(data)
        line("ok" if n else "warn", fname, f"{n} записей")
    except Exception as e:
        line("bad", fname, f"битый JSON: {e}")

print(f"\nИтого: {GREEN}{ok_n} ok{RESET}, {YEL}{warn_n} warn{RESET}, {RED}{bad_n} проблем{RESET}")
if bad_n == 0:
    print("Готово к запуску: python discover.py  →  python main.py")
else:
    print("Впиши недостающее в .env (и/или sources.json), потом запусти снова.")
