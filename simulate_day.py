"""Forecast of which events would get their own post on a given local day, using
the live ranking against the current database (nothing is written except cached
LLM interest scores).
    .venv/bin/python simulate_day.py [YYYY-MM-DD]     (default: tomorrow)
It is a FORECAST: new events, changed texts and the posts made earlier that day
will move the result."""
import asyncio
import sys
from datetime import datetime, timedelta, timezone

import config
import ranking
import scheduling


async def main() -> None:
    off = timedelta(hours=config.TZ_OFFSET_HOURS)
    if len(sys.argv) > 1:
        day = datetime.fromisoformat(sys.argv[1])
    else:
        day = (datetime.now(timezone.utc) + off).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None) + timedelta(days=1)
    t = (day.replace(hour=config.QUIET_END_HOUR) - off).replace(tzinfo=timezone.utc)
    end = (day.replace(hour=config.QUIET_START_HOUR) - off).replace(tzinfo=timezone.utc)

    pool = {e["id"]: e for e in ranking.open_candidates(t, set())}
    pool.update({e["id"]: e for e in ranking.open_candidates(end, set())})
    await ranking.prefetch_interest(list(pool.values()), t, limit=40)

    recent = ranking.recent_posts()
    used: set = set()
    print(f"Прогноз отдельных постов на {day.date()} (интервал {config.POST_MIN_INTERVAL_MIN} мин, лимит {config.DAILY_CAP}, порог {config.RANK_MIN})")
    n = 0
    while t < end and n < config.DAILY_CAP:
        cands = [e for e in ranking.open_candidates(t, used)
                 if not scheduling.has_ended(e, t) and not scheduling.reg_deadline_passed(e, t)]
        def urgent(e):
            s = scheduling._start_utc(e)
            return s is not None and s - t <= timedelta(hours=config.URGENT_WINDOW_HOURS)
        scored = sorted(((ranking.score(e, t, recent), e) for e in cands), key=lambda x: -x[0])
        pick = next(((sc, e) for sc, e in scored if sc >= config.RANK_MIN or urgent(e)), None)
        slot = (t + off).strftime("%H:%M")
        if pick:
            sc, e = pick
            i = ranking.cached_interest(e)
            print(f"{slot}  {sc:.2f}  {(e.get('title') or '')[:52]}  [{e.get('category')}]  "
                  f"{e.get('date')} {e.get('time') or ''}  интерес={'нет' if i is None else f'{i:.1f}'}")
            used.add(e["id"])
            recent.insert(0, {"category": e.get("category"), "place": e.get("place")})
            recent = recent[:4]
            n += 1
        else:
            print(f"{slot}  (нет кандидата выше порога, кандидатов: {len(cands)})")
        t += timedelta(minutes=config.POST_MIN_INTERVAL_MIN)


asyncio.run(main())
