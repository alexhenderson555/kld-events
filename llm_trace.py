"""Which gateway fails and with what on a real extraction call? Wraps every client's
messages.create, runs normalize_all on a sample text, prints a line per attempt.
    .venv/bin/python llm_trace.py"""
import asyncio
import time
from datetime import date

import llm
from normalizer import normalize_all

for client, gw in llm._CLIENTS:
    orig = client.messages.create
    host = (gw.get("base_url") or "").split("//")[-1]

    async def traced(*a, _orig=orig, _host=host, **k):
        t0 = time.time()
        try:
            r = await _orig(*a, **k)
            print(f"{_host:24} ok {time.time()-t0:4.1f}s")
            return r
        except Exception as e:
            print(f"{_host:24} FAIL {time.time()-t0:4.1f}s {type(e).__name__}: {str(e)[:150]}")
            raise
    client.messages.create = traced

TEXT = ("Ноябрьский блиц\n\nв воскресенье встречаемся в знакомой локации, будем играть в шахматы\n\n"
        "вход свободный, регистрация обязательна\n\n5 туров / 5+3\n\n22.11 / 19:00\nКоммуналка, ул. Карла Маркса, 18")


async def main() -> None:
    try:
        evs = await normalize_all(TEXT, "repchesskld", date(2026, 11, 16), source_bio="")
        print("событий:", len(evs), [(e.get("title"), e.get("date")) for e in evs])
    except Exception as e:
        print("итог: ошибка", type(e).__name__, str(e)[:120])


asyncio.run(main())
