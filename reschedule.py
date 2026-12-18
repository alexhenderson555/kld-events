"""
One-off: rebuild the posting schedule cleanly.

Step A — fix date ranges: re-normalize exhibition/festival/market candidates so
         multi-day runs get date_end (and start date), not their LAST day.
Step B — optimize the queue: drop grands, past events and duplicates, then lay
         the survivors on optimal slots, each spaced at least POST_MIN_INTERVAL_MIN
         apart (soonest events first, each posted before it starts). Everything
         else is marked rejected so the moderation views stop showing junk.
Run on the server AFTER deploying the updated modules (so date_end column exists).

2026-08-29: previously packed candidates onto a flat 30-min grid regardless of
the live POST_MIN_INTERVAL_MIN throttle — fine back when the default interval
WAS 30 min, but after cutting posting cadence (strategy review:
docs/strategy/2026-08-29-mvp-review.md) a 30-min-apart assignment for 100+
candidates just recreated a fresh "post_at already overdue" backlog within a
few hours, since the live scheduler only actually fires one post per
POST_MIN_INTERVAL_MIN regardless of how many are "due". Spacing assignments
to match real throughput keeps post_at meaningful (an actually-plannable slot,
not an immediately-stale timestamp) instead of just moving the same problem
a few hours down the road.
"""

import asyncio
from datetime import date, datetime, timedelta, timezone

import db
import scheduling
from config import TZ_OFFSET_HOURS, QUIET_START_HOUR, QUIET_END_HOUR, POST_MIN_INTERVAL_MIN
from normalizer import normalize
from reader import _norm, _title_core, _place_core, _GENERIC, _time_close

KLD = timedelta(hours=TZ_OFFSET_HOURS)
RANGED = {"выставка", "фестиваль", "ярмарка/маркет"}


def _overlap(a: dict, b: dict) -> bool:
    """Do the two events' date spans intersect? (single day = span of one day)."""
    a1, b1 = a.get("date"), b.get("date")
    if not a1 or not b1:
        return False
    a2 = a.get("date_end") or a1
    b2 = b.get("date_end") or b1
    return a1 <= b2 and b1 <= a2


def _dup(a: dict, b: dict) -> bool:
    # range-aware: same event can appear once as a single date, once as a span
    if not _overlap(a, b):
        return False
    tca, tcb = _title_core(a.get("title")), _title_core(b.get("title"))
    if len(tca & tcb) >= 2:
        return True
    same_day = a.get("date") == b.get("date")
    ta, tb = _norm(a.get("time")), _norm(b.get("time"))
    # identical start time + a shared DISTINCTIVE (non-generic) title word = dup
    if same_day and ta and tb and ta == tb and ((tca & tcb) - _GENERIC):
        return True
    # venue+time fallback: scoped to the SAME calendar day — otherwise a
    # long-running exhibition "overlaps" (and would dup-match) every unrelated
    # single-evening event ever held at that venue
    if not same_day:
        return False
    pa, pb = _place_core(a.get("place")), _place_core(b.get("place"))
    if not (pa and pb and (pa & pb)):
        return False
    # 2026-08-29: briefly loosened exact-time to _time_close (180min) — but
    # venue alone is too generic for multi-event venues without ALSO
    # requiring a shared title word (real incident: 60 false-positive pairs
    # from unrelated same-address shows). See reader._find_duplicate for the
    # matching (and more detailed) fix.
    if not ta or not tb:
        return True
    if ta == tb:
        return True
    return _time_close(ta, tb) and bool((tca & tcb) - _GENERIC)


def _in_quiet(local_hour: int) -> bool:
    if QUIET_START_HOUR <= QUIET_END_HOUR:
        return QUIET_START_HOUR <= local_hour < QUIET_END_HOUR
    return local_hour >= QUIET_START_HOUR or local_hour < QUIET_END_HOUR


def _grid(n: int, now: datetime) -> list:
    """n free half-hour daytime UTC slots starting shortly after `now`."""
    cur = (now + timedelta(minutes=10)).replace(second=0, microsecond=0)
    add = (30 - cur.minute % 30) % 30
    cur += timedelta(minutes=add)
    slots = []
    guard = 0
    while len(slots) < n and guard < 24 * 60:
        if not _in_quiet((cur + KLD).hour):
            slots.append(cur)
        cur += timedelta(minutes=30)
        guard += 1
    return slots


async def main():
    db.init()
    today = date.today().isoformat()
    now = datetime.now(timezone.utc)
    now_local_hm = (now + KLD).strftime("%H:%M")

    active = db.list_active(500)
    cand = [e for e in active if e["status"] in ("pending", "scheduled")]
    # routine classes (SOLO_BAN_RE) are never given their own post slot; they stay
    # pending and still appear on the day and week boards
    import config as _cfg
    for e in cand:
        if _cfg.is_solo_banned(e) and e["status"] == "scheduled":
            db.set_status(e["id"], "pending")
    cand = [e for e in cand if not _cfg.is_solo_banned(e)]
    posted = [e for e in active if e["status"] == "posted"]

    # --- Step A: fix multi-day date ranges -------------------------------------
    fixed = 0
    for e in cand:
        if e.get("category") in RANGED and not e.get("date_end") and e.get("raw_text"):
            try:
                ne = await normalize(e["raw_text"], source=e.get("source") or "",
                                     post_date=date.today())
            except Exception:
                ne = None
            if ne and ne.get("date"):
                db.update_event(e["id"], date=ne["date"], date_end=ne.get("date_end"))
                e["date"], e["date_end"] = ne["date"], ne.get("date_end")
                if ne.get("date_end"):
                    fixed += 1
                    print(f"  диапазон #{e['id']}: {ne['date']} → {ne['date_end']} ({e.get('title','')[:40]})")

    # --- Step B: filter + dedup ------------------------------------------------
    accepted, rejected = [], []
    for e in sorted(cand, key=lambda x: (x.get("date") or "9999", x.get("time") or "99:99", x["id"])):
        eff_end = e.get("date_end") or e.get("date")
        reason = None
        if e.get("is_grand"):
            reason = "гранд"
        elif not e.get("date"):
            reason = "без даты"
        elif eff_end < today:
            reason = "прошло"
        elif (e["date"] == today and not e.get("date_end")
              and e.get("time") and e["time"] < now_local_hm):
            reason = "сегодня уже прошло"
        elif any(_dup(e, p) for p in posted):
            reason = "дубль опубликованного"
        elif any(_dup(e, a) for a in accepted):
            reason = "дубль в очереди"
        if reason:
            rejected.append((e, reason))
        else:
            accepted.append(e)

    # --- assign optimal slots (5-day lead window, category time-of-day) --------
    # EDF: soonest events first so they claim their (tighter) windows before
    # later ones; a shared `taken` set prevents any two landing on one slot.
    # `min_next` additionally forces each assignment to be at least
    # POST_MIN_INTERVAL_MIN after the previous one — passing it as `now` to
    # optimal_slot pushes its search window forward without duplicating its
    # quiet-hours/lead-time/category-band logic here.
    taken: set = set()
    min_next = now
    scheduled = 0
    skipped_no_slot = 0
    for e in sorted(accepted, key=lambda x: (x.get("date") or "9999", x.get("time") or "99:99")):
        slot = scheduling.optimal_slot(e, now=max(now, min_next), taken=taken)
        if slot is None:
            # no POST_MIN_INTERVAL_MIN-respecting slot before this event starts —
            # drop it rather than force it onto an already-taken slot.
            skipped_no_slot += 1
            continue
        min_next = slot + timedelta(minutes=POST_MIN_INTERVAL_MIN)
        db.set_post_at(e["id"], slot.isoformat())
        # automatic slots stay 'pending': only a human's 🕒 makes an event 'scheduled',
        # and that path publishes at the exact time while ignoring the daily cap,
        # quiet hours and the ranking (it would have turned these slots into a queue)
        db.set_status(e["id"], "pending")
        scheduled += 1
        loc = (slot + KLD).strftime("%d.%m %H:%M")
        print(f"  ⏰ {loc} #{e['id']} [{e.get('category')}] {e.get('headline') or e.get('title','')[:42]}")

    for e, reason in rejected:
        db.set_status(e["id"], "rejected")

    print(f"\nисправлено диапазонов: {fixed}")
    print(f"запланировано: {scheduled} (не чаще раза в {POST_MIN_INTERVAL_MIN} мин)")
    if skipped_no_slot:
        print(f"пропущено (не влезло до начала события без нарушения интервала): {skipped_no_slot}")
    print(f"отсеяно: {len(rejected)} — " +
          ", ".join(f"{r}" for _, r in rejected[:12]) + ("…" if len(rejected) > 12 else ""))


if __name__ == "__main__":
    asyncio.run(main())
