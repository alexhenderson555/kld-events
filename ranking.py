"""Which of the publishable events deserves the next slot.

The channel can only post a handful of events a day, so the scheduler should not
take the first one that is due but the best one among everything whose announce
window is open. Score in 0..1, five signals:

  interest  (0.35) an LLM judges, once per event and cached, how worth a separate
                   post it is for a young Kaliningrad audience (a one-off gig beats
                   the weekly yoga class)
  complete  (0.20) how much the card actually says: date, time, place, price,
                   photo, ticket/source link, a real summary
  source    (0.15) track record of the channel: share of its events that were not
                   rejected and not duplicates (Laplace-smoothed)
  audience  (0.15) what our own published posts earned: views of the category and
                   the source relative to the channel average (shrunk to neutral
                   while there is little data)
  urgency   (0.15) soon is better than far away

minus a diversity penalty (same category or venue as one of the last posts).
Once taste.py has enough decisions of the moderator, 25% of the score is taste.
"""
import asyncio
import os
import time
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel

import db
import scheduling
import editorial
import growth
import taste
from config import LEAD_DAYS, is_solo_banned

W = {"interest": 0.35, "complete": 0.20, "source": 0.15, "audience": 0.15, "urgency": 0.15}
USE_LLM = os.environ.get("RANK_USE_LLM", "1") not in ("0", "false", "")
_STATS_TTL = 600
_INTEREST_RETRY_SEC = 600
_interest_retry_after: dict[int, float] = {}
_stats = {"t": 0.0, "source": {}, "cat_views": {}, "src_views": {}, "mean_views": None}


class _Interest(BaseModel):
    score: int = 5          # 1..10
    reason: str = ""


_SYSTEM = (
    "Ты редактор городского канала «Нишевый Калининград» для молодых жителей города (20-40 лет). "
    "Из десятков анонсов в день отдельным постом выходят единицы. Оцени по шкале 1-10, насколько "
    "событие достойно ОТДЕЛЬНОГО поста. Выше: разовое и необычное, понятная ценность, живой формат, "
    "камерная атмосфера, редкая возможность, хорошо подходит для компании. Ниже: рутина "
    "(еженедельные занятия, стандартные тренировки), реклама услуг, размытое описание без деталей, "
    "то, что интересно узкой группе. 1-3 слабое, 4-6 обычное, 7-10 сильное. "
    "Верни только JSON {\"score\": число, \"reason\": \"одна короткая фраза\"}."
)


def _refresh_stats() -> None:
    if time.time() - _stats["t"] < _STATS_TTL:
        return
    with db.closing(db._conn()) as c:
        rows = c.execute("SELECT source, category, status, title, date, views FROM events").fetchall()
    seen = {}
    for r in rows:
        k = ((r["title"] or "").lower().strip(), r["date"] or "")
        seen[k] = seen.get(k, 0) + 1
    per = {}
    for r in rows:
        s = (r["source"] or "").lstrip("@")
        n, bad = per.get(s, (0, 0))
        k = ((r["title"] or "").lower().strip(), r["date"] or "")
        per[s] = (n + 1, bad + (1 if r["status"] == "rejected" or seen[k] > 1 else 0))
    _stats["source"] = {s: (n - bad + 1) / (n + 2) for s, (n, bad) in per.items()}  # Laplace
    vs = [r for r in rows if r["status"] == "posted" and r["views"]]
    _stats["mean_views"] = (sum(r["views"] for r in vs) / len(vs)) if vs else None
    cat, src = {}, {}
    for r in vs:
        cat.setdefault(r["category"], []).append(r["views"])
        src.setdefault((r["source"] or "").lstrip("@"), []).append(r["views"])
    _stats["cat_views"], _stats["src_views"] = cat, src
    _stats["t"] = time.time()


def _fit(values: list | None, mean: float | None, k: float = 3.0) -> float:
    """views of a group vs the channel mean, shrunk toward neutral 0.5 with few posts."""
    if not values or not mean:
        return 0.5
    m = (sum(values) + k * mean) / (len(values) + k)
    ratio = m / mean
    return ratio / (1 + ratio)


def completeness(ev: dict) -> float:
    timeless_ok = (ev.get("category") or "") in ("выставка", "экскурсия")
    s = 0.0
    s += 0.15 if ev.get("date") else 0
    s += 0.15 if (ev.get("time") or timeless_ok) else 0
    s += 0.20 if ev.get("place") else 0
    s += 0.10 if ev.get("price") or ev.get("reg_info") else 0
    mp = ev.get("media_path")
    if mp and mp == ev.get("generated_cover"):
        mp = None
    s += 0.15 if mp and os.path.exists(mp) else 0
    s += 0.10 if (ev.get("url") or ev.get("source_url")) else 0
    s += 0.15 if len((ev.get("summary") or "")) >= 40 else 0
    return s


def urgency(ev: dict, now: datetime) -> float:
    start = scheduling._start_utc(ev)
    if start is None:
        return 0.3
    hours = (start - now).total_seconds() / 3600
    if hours <= 0:                      # ongoing (exhibition, multi-day)
        return 0.6
    return 1.0 if hours <= 24 else 0.75 if hours <= 72 else 0.5 if hours <= 120 else 0.3


def recent_posts(n: int = 4) -> list:
    with db.closing(db._conn()) as c:
        return [dict(r) for r in c.execute(
            "SELECT category, place FROM events WHERE status='posted' AND posted_at IS NOT NULL "
            "ORDER BY posted_at DESC LIMIT ?", (n,)).fetchall()]


def diversity_penalty(ev: dict, recent: list | None = None) -> float:
    if recent is None:
        recent = recent_posts()
    def core(p): return (p or "").split(",")[0].lower().strip()[:14]
    pen = 0.0
    for r in recent:
        if r.get("category") and r.get("category") == ev.get("category"):
            pen += 0.12
        if core(r.get("place")) and core(r.get("place")) == core(ev.get("place")):
            pen += 0.20
    return min(pen, 0.4)


def cached_interest(ev: dict) -> float | None:
    v = db.get_meta(f"rank_interest:{ev['id']}")
    try:
        return float(v) if v is not None else None
    except ValueError:
        return None


def score(ev: dict, now: datetime | None = None, recent: list | None = None) -> float:
    now = now or datetime.now(timezone.utc)
    _refresh_stats()
    src = (ev.get("source") or "").lstrip("@")
    interest = cached_interest(ev)
    interest = 0.5 if interest is None else interest
    source_q = _stats["source"].get(src, 0.6)
    mean = _stats["mean_views"]
    aud = (_fit(_stats["cat_views"].get(ev.get("category")), mean)
           + _fit(_stats["src_views"].get(src), mean)) / 2
    total = (W["interest"] * interest + W["complete"] * completeness(ev) + W["source"] * source_q
             + W["audience"] * aud + W["urgency"] * urgency(ev, now))
    total -= diversity_penalty(ev, recent)
    if taste.enough_data():
        total = 0.75 * total + 0.25 * taste.taste_score(ev.get("source"), ev.get("category"), ev.get("is_grand"))
    return max(0.0, min(1.0, total + editorial.bias(ev) + growth.bonus(ev)))


async def _judge(ev: dict, sem: asyncio.Semaphore) -> None:
    import llm
    user = (f"Название: {ev.get('title')}\nКатегория: {ev.get('category')}\nМесто: {ev.get('place')}\n"
            f"Дата: {ev.get('date')} {ev.get('time') or ''}\nЦена: {ev.get('price') or 'не указана'}\n"
            f"Описание: {(ev.get('summary') or '')[:500]}\nИсточник: {ev.get('source')}")
    async with sem:
        try:
            r = await asyncio.wait_for(llm.parse_json(_SYSTEM, user, _Interest, max_tokens=120), timeout=40)
        except Exception as e:
            print(f"[rank] interest failed for #{ev['id']}: {type(e).__name__}")
            r = None
    if r is not None:
        db.set_meta(f"rank_interest:{ev['id']}", str(max(1, min(10, r.score)) / 10))
    else:
        _interest_retry_after[ev["id"]] = time.monotonic() + _INTEREST_RETRY_SEC


async def prefetch_interest(evs: list, now: datetime | None = None, limit: int = 10) -> None:
    """LLM-judge the best-looking candidates that have no cached verdict yet."""
    if not USE_LLM:
        return
    now = now or datetime.now(timezone.utc)
    clock = time.monotonic()
    for event_id, until in list(_interest_retry_after.items()):
        if until <= clock:
            del _interest_retry_after[event_id]
    todo = [e for e in evs if e["id"] not in _interest_retry_after
            and not db.board_only_source(e) and not scheduling.is_personal_gathering(e)
            and not scheduling.too_late_for_autopost(e, now) and cached_interest(e) is None]
    todo.sort(key=lambda e: -(completeness(e) + urgency(e, now)))
    todo = todo[:limit]
    if todo:
        sem = asyncio.Semaphore(4)
        await asyncio.gather(*(_judge(e, sem) for e in todo))


def open_candidates(now: datetime, exclude_ids: set) -> list:
    """Pending, non-grand, detailed events whose announce window is open now
    (LEAD_DAYS before the start until _min_lead_hours before it; ongoing
    multi-day events always), whether or not a slot was planned for them."""
    out = []
    for ev in db.list_pending(600):
        if (ev["id"] in exclude_ids or not ev.get("carded") or ev.get("is_grand")
                or not ev.get("date") or is_solo_banned(ev) or db.board_only_source(ev)):
            continue
        if not scheduling.has_details(ev):
            continue
        if scheduling.reg_deadline_passed(ev, now) or scheduling.one_day_announcement_without_time_is_late(ev, now):
            continue
        start = scheduling._start_utc(ev)
        if start is None:
            continue
        ongoing = bool(ev.get("date_end")) and start <= now and not scheduling.has_ended(ev, now)
        min_lead = scheduling._min_lead_hours(ev)
        if not ongoing and not (start - timedelta(days=LEAD_DAYS) <= now <= start - timedelta(hours=min_lead)):
            continue
        out.append(ev)
    return out
