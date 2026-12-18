"""
Offline dry-run: feed a raw post -> see the exact published result.

No Telegram needed — only ANTHROPIC_API_KEY. Use it to calibrate the extractor
and copywriter on real posts before going live.

    python test_pipeline.py                    # runs the built-in samples
    python test_pipeline.py path/to/post.txt   # runs your own post text
    echo "текст поста" | python test_pipeline.py -
"""

import asyncio
import sys
from datetime import date

from composer import compose
from normalizer import normalize
import render

SAMPLES = [
    # a real-ish announcement with price + registration via a person + venue handle
    """Друзья! В эту пятницу собираемся на разговорный клуб в баре Терапия 🍸
Уровень B1+, тема — путешествия. Начало в 19:00.
Вход 300 руб, запись обязательна у @kld_speaking. Наш канал: @terapiabar""",
    # a free out-of-town trip
    """Выезжаем на Куршскую косу в субботу! Сбор в 9:00 у Южного вокзала.
Пеший маршрут ~10 км, бесплатно, просто приходите. Подробности: t.me/koseevo""",
    # not an event — should be filtered out
    """Ребята, а кто знает где в городе починить велосипед недорого?""",
]


async def run_one(text: str) -> None:
    print("=" * 60)
    print("ВХОД:\n" + text.strip())
    print("-" * 60)
    ev = await normalize(text, source="тест", post_date=date.today())
    if ev is None:
        print("→ НЕ СОБЫТИЕ (отфильтровано)\n")
        return
    ev["headline"], ev["body"] = await compose(ev)
    ev.setdefault("id", 0)
    print("СТРУКТУРА:")
    for k in ("category", "date", "time", "place", "price", "reg_info",
              "reg_contact", "venue_link", "url"):
        if ev.get(k):
            print(f"  {k}: {ev[k]}")
    print("\nПОСТ (как уйдёт в канал):\n")
    print(render.fmt(ev))
    print()


async def main() -> None:
    if len(sys.argv) > 1:
        arg = sys.argv[1]
        text = sys.stdin.read() if arg == "-" else open(arg, encoding="utf-8").read()
        await run_one(text)
    else:
        for s in SAMPLES:
            await run_one(s)


if __name__ == "__main__":
    asyncio.run(main())
