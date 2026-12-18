"""Read-only preview of the ranking: who would win the next slots.
    .venv/bin/python rank_preview.py [N]      (N candidates to show, default 25)
Judges missing 'interest' scores with the LLM (cached in meta, a few cents)."""
import asyncio
import sys
from datetime import datetime, timezone

import db
import ranking
import scheduling


async def main() -> None:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 25
    now = datetime.now(timezone.utc)
    cands = ranking.open_candidates(now, set())
    print(f"открытых кандидатов: {len(cands)}")
    await ranking.prefetch_interest(cands, now, limit=30)
    recent = ranking.recent_posts()
    rows = sorted(((ranking.score(e, now, recent), e) for e in cands), key=lambda x: -x[0])
    for sc, e in rows[:n]:
        i = ranking.cached_interest(e)
        print(f"{sc:.2f} i={'-' if i is None else f'{i:.1f}'} c={ranking.completeness(e):.2f} "
              f"u={ranking.urgency(e, now):.2f} #{e['id']} [{e.get('category')}] {(e.get('title') or '')[:50]} | {(e.get('place') or '')[:28]}")
    below = sum(1 for sc, _ in rows if sc < 0.45)
    print(f"ниже порога 0.45: {below} из {len(rows)}")


asyncio.run(main())
