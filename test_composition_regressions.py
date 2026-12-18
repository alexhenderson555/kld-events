"""
Regression tests for composition-quality bugs found in production (2026-08).
Offline — no LLM/network/Telegram calls, mirrors selftest.py's style/pattern.

Each check is tied to a real incident so a future refactor can't silently
reopen it. Run:

    python test_composition_regressions.py
"""

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import db

db.DB_PATH = Path(tempfile.gettempdir()) / "kld_composition_selftest.db"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
db.init()

import reader
import scheduling
import composer

ok = 0
def check(cond, label):
    global ok
    assert cond, f"FAILED: {label}"
    ok += 1
    print(f"  ok · {label}")


def _base_ev(**over):
    ev = {
        "dedup_hash": over.pop("dedup_hash", f"h{ok}_{len(over)}_{id(over)}"),
        "source": "@testsrc", "raw_text": "…", "title": "Событие", "category": "другое",
        "date": "2026-09-01", "date_end": None, "time": "18:00", "place": "Место",
        "url": None, "venue_link": None, "source_url": None,
        "price": None, "reg_info": None, "reg_contact": None, "reg_deadline": None,
        "summary": "…", "headline": "Заголовок", "body": "Текст.",
        "media_path": None, "post_at": None, "is_grand": False,
    }
    ev.update(over)
    return ev


# ---------------------------------------------------------------------------
# scheduling.price_reg_info_contradicts
# real incident: source said only "🎟 Билеты", extraction fabricated BOTH
# price='платное (билеты есть)' AND reg_info='свободный вход' — a reader saw
# "💰 платное" and "🎫 свободный вход" on adjacent lines of the same post.
# ---------------------------------------------------------------------------
print("scheduling.price_reg_info_contradicts")

check(scheduling.price_reg_info_contradicts(
    {"price": "платное (билеты есть)", "reg_info": "свободный вход"}),
    "paid price + free-entry reg_info -> contradiction")

check(scheduling.price_reg_info_contradicts(
    {"price": "350 ₽", "reg_info": "свободный вход"}),
    "explicit amount + free-entry reg_info -> contradiction")

check(not scheduling.price_reg_info_contradicts(
    {"price": "0 руб.", "reg_info": "свободный вход"}),
    "zero amount + free-entry reg_info -> NOT a contradiction (genuinely free)")

check(not scheduling.price_reg_info_contradicts(
    {"price": "350 ₽", "reg_info": "по записи"}),
    "paid price + booking-required reg_info -> NOT a contradiction")

check(not scheduling.price_reg_info_contradicts(
    {"price": None, "reg_info": "свободный вход"}),
    "no price at all -> NOT a contradiction")

check(not scheduling.price_reg_info_contradicts(
    {"price": "350 ₽", "reg_info": None}),
    "no reg_info at all -> NOT a contradiction")


# ---------------------------------------------------------------------------
# scheduling.reg_deadline_passed
# real incidents: "ПОДАЧА ЗАЯВОК ДО 8 АВГУСТА" published Aug 12 (event Aug 15);
# "открываю до 14 августа" published Aug 15 (event Aug 21) — both promoted an
# already-closed signup window.
# ---------------------------------------------------------------------------
print("scheduling.reg_deadline_passed")

now = datetime(2026, 8, 12, 12, 0, tzinfo=timezone.utc)
check(scheduling.reg_deadline_passed({"reg_deadline": "2026-08-08"}, now),
      "deadline 4 days before now -> passed")
check(not scheduling.reg_deadline_passed({"reg_deadline": "2026-08-20"}, now),
      "deadline in the future -> not passed")
check(not scheduling.reg_deadline_passed({"reg_deadline": None}, now),
      "no deadline set -> not passed")


# ---------------------------------------------------------------------------
# reader._find_photo_for — category guard
# real incident: a one-off padel training session ("спорт/актив") borrowed a
# stand-up club's photo ("стендап/комедия") via 2-word title overlap; adding
# 2+ words in common was never enough on its own once categories can differ.
# ---------------------------------------------------------------------------
print("reader._find_photo_for: category guard")

db.insert_pending(_base_ev(
    dedup_hash="locostandup1", category="стендап/комедия",
    title="Разовая тренировка по паделу с тренерами",  # deliberately colliding title
    place="Локация, Юбилейная 18", media_path="/media/venue_locostandup.jpg"))

padel_ev = _base_ev(
    title="Разовая тренировка по паделу с тренерами", category="спорт/актив",
    place="Padel Friends, Юбилейная, 18")
check(reader._find_photo_for(padel_ev) is None,
      "cross-category title-overlap no longer borrows a photo")

db.insert_pending(_base_ev(
    dedup_hash="padel_match", category="спорт/актив",
    title="Разовая тренировка по паделу с тренерами",
    place="Padel Friends, Юбилейная, 18", media_path="/media/venue_padelfriends.jpg"))
check(reader._find_photo_for(padel_ev) == "/media/venue_padelfriends.jpg",
      "same-category title-overlap still borrows correctly")


# ---------------------------------------------------------------------------
# reader._find_photo_for — "день рождения" generic-word guard
# real incident: 4 unrelated birthday events (park, clinic/shelter, bar,
# shelter again) at 4 different venues all shared "день"+"рождения" as their
# only 2 non-generic words and one photo landed on all of them.
# ---------------------------------------------------------------------------
print("reader._find_photo_for: «день рождения» guard")

db.insert_pending(_base_ev(
    dedup_hash="bday1", category="детское",
    title="День рождения «Парка Янтарного периода»",
    place="Парк Янтарного периода, Светлогорск", media_path="/media/park.jpg"))

bday_ev = _base_ev(
    title="День рождения приюта Тимвилль — встреча в Калининграде",
    category="волонтёрство", place="Клиника Милосердие, ул. 1812 года, 67А")
check(reader._find_photo_for(bday_ev) is None,
      "unrelated same-phrase birthday events at different venues don't share a photo")


# ---------------------------------------------------------------------------
# reader._TOPIC_CAPS matchers
# real incident: favorcenter posted 3 same-day classes ("Детская арт-терапия",
# "Йога-терапия: коррекция осанки", "Ритм и Движение") — only the middle
# title contains "йог", so a title-only cap let the other two through.
# ---------------------------------------------------------------------------
print("reader._TOPIC_CAPS matchers")

names = {name: matcher for name, matcher, cap in reader._TOPIC_CAPS}
check("йога" in names and "favorcenter" in names and "namaste" in names,
      "expected cap groups are registered")

check(names["йога"]({"title": "Йога-терапия: коррекция осанки"}),
      "title-based matcher catches an explicit «йог» mention")
check(not names["йога"]({"title": "Ритм и Движение"}),
      "title-based matcher correctly misses a same-venue class with no «йог» in the name")
check(names["favorcenter"]({"source": "favorcenter"}),
      "source-based matcher catches ANY favorcenter post regardless of title")
check(names["favorcenter"]({"source": "@favorcenter"}),
      "source-based matcher tolerates a leading @")
check(not names["favorcenter"]({"source": "padelfriends_kaliningrad"}),
      "source-based matcher doesn't false-positive on an unrelated channel")
check(names["namaste"]({"place": "NAMASTE (йога), А. Невского 36Б"})
      and names["namaste"]({"place": "NAMASTE"}),
      "place-based matcher catches NAMASTE regardless of which account posted it")
check(not names["namaste"]({"place": "Третьяковка Калининград"}),
      "place-based matcher doesn't false-positive on an unrelated venue")


# ---------------------------------------------------------------------------
# composer._has_foreign_script
# real incident: a stray run of CJK/Arabic/Korean characters mid-sentence in
# an otherwise-Russian composed post.
# ---------------------------------------------------------------------------
print("composer._has_foreign_script")

check(not composer._has_foreign_script("Обычный текст на русском."),
      "plain Russian text -> no foreign script detected")
check(composer._has_foreign_script("Текст с 日本語 внутри."),
      "CJK run mid-sentence -> detected")
check(composer._has_foreign_script("مرحبا mixed in"),
      "Arabic run -> detected")


# ---------------------------------------------------------------------------
# db: reg_deadline actually persists round-trip
# real incident: reg_deadline was extracted by the normalizer and checked by
# scheduling.reg_deadline_passed, but was missing from insert_pending's
# column list — every extracted deadline was silently discarded on insert.
# ---------------------------------------------------------------------------
print("db: reg_deadline persistence")

rid = db.insert_pending(_base_ev(dedup_hash="deadline1", reg_deadline="2026-08-08"))
got = db.get(rid)
check(got.get("reg_deadline") == "2026-08-08", "reg_deadline survives insert_pending -> get round-trip")


# ---------------------------------------------------------------------------
# scheduling._min_lead_hours — region towns get extra notice
# real incident: an Edith Piaf show in Светлогорск published with only the
# standard in-city gap (3h), leaving barely enough time to notice, decide,
# and drive out before curtain.
# ---------------------------------------------------------------------------
print("scheduling._min_lead_hours")

from config import MIN_LEAD_HOURS, REGION_EXTRA_LEAD_HOURS

check(scheduling._min_lead_hours({"place": "Янтарь холл, Ленина 11, Светлогорск"})
      == MIN_LEAD_HOURS + REGION_EXTRA_LEAD_HOURS,
      "out-of-town place gets MIN_LEAD_HOURS + REGION_EXTRA_LEAD_HOURS")
check(scheduling._min_lead_hours({"place": "Бар Терапия, ул. Больничная 5"}) == MIN_LEAD_HOURS,
      "in-city place (no region town named) keeps the plain minimum")
check(scheduling._min_lead_hours({"place": None}) == MIN_LEAD_HOURS,
      "no place at all keeps the plain minimum")


# ---------------------------------------------------------------------------
# scheduling.has_details — a missing time keeps an event off the schedule
# real complaint: _start_utc() defaults an unknown time to 23:59 so a
# timeless event could still get slotted "any time on its own day" — reads to
# a subscriber as a real, timed announcement when the source never actually
# said when it starts. Timeless events now wait for enrichment instead.
# ---------------------------------------------------------------------------
print("scheduling.has_details: requires a real time")

check(not scheduling.has_details({"place": "Бар Терапия", "time": None, "summary": ""}),
      "no time at all -> not postable yet")
check(scheduling.has_details({"place": "Бар Терапия", "time": "19:00", "summary": ""}),
      "place + time + non-vague copy -> postable")


# ---------------------------------------------------------------------------
# scheduling.optimal_slot — overflow never lands after the event's own start
# real incident 2026-08-29: a bulk reschedule packed the near-term queue so
# densely that several SAME-DAY events found no free grid slot before their
# own start; the uncapped overflow fallback then happily scanned 60 days
# forward and returned dates for same-day events landing ~2 WEEKS later —
# the posts would have gone out promoting events long since finished.
# ---------------------------------------------------------------------------
print("scheduling.optimal_slot: overflow never lands after the event's own start")

_now = datetime(2026, 8, 29, 15, 0, tzinfo=timezone.utc)
_event_start = datetime(2026, 8, 29, 17, 0, tzinfo=timezone.utc)  # 2h away
_ev_soon = _base_ev(title="Тест на грани", category="другое", place="Калининград",
                    date="2026-08-29", time="19:00")  # local 19:00 = 17:00 UTC
# saturate every 15-min grid point between now and the event, forcing the
# overflow fallback to actually engage
_saturated = set()
_t = _now
while _t <= _event_start:
    _saturated.add(_t.strftime("%Y-%m-%dT%H:%M"))
    _t += timedelta(minutes=15)
_slot = scheduling.optimal_slot(_ev_soon, now=_now, taken=_saturated, urgent=True)
check(_slot is None,
      "fully saturated near-term queue waits for moderation instead of forcing a collision")


# ---------------------------------------------------------------------------
# scheduling._taken_slots — 'scheduled' posts block symmetrically, 'pending'
# ones don't (real complaint: several 15-30min gaps landed right before a
# manually-scheduled post; real incident when this was first "fixed" by
# blocking symmetrically for EVERYTHING — a chain of same-interval pending
# posts collapsed into one solid unbroken span with zero free slots anywhere
# in it. Scoping the symmetric block to 'scheduled' only, which is sparse and
# never chains that tightly, fixes the complaint without repeating that
# incident.)
# ---------------------------------------------------------------------------
print("scheduling._taken_slots: scheduled blocks both ways, pending only forward")

from config import POST_MIN_INTERVAL_MIN

# dates are relative to real "today" (not hardcoded) because _taken_slots()
# reads db.list_active(), which filters on SQLite's real date('now') — a
# fixed literal date silently drops out of that window as real time passes it
# (bit us once: a 2026-08-30 fixture stopped matching once "today" rolled
# past it).
_today = datetime.now(timezone.utc).date()
_sched_day = _today + timedelta(days=2)
_sched_at = datetime(_sched_day.year, _sched_day.month, _sched_day.day,
                      17, 0, tzinfo=timezone.utc).isoformat()
_rid_sched = db.insert_pending(_base_ev(
    dedup_hash="sched1", date=_sched_day.isoformat(), time="19:00", post_at=_sched_at))
db.set_status(_rid_sched, "scheduled")

_taken = scheduling._taken_slots()
_before_key = (datetime.fromisoformat(_sched_at)
               - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M")
check(_before_key in _taken,
      "a grid point just before a 'scheduled' post is blocked (closes the reported gap)")

# a chain of 'pending' posts exactly POST_MIN_INTERVAL_MIN apart must still
# tile with NO gaps between them — the specific failure mode of the
# symmetric-everywhere version.
_chain_day = _today + timedelta(days=3)  # different day than the 'scheduled'
# fixture above, so its block window can't overlap this
_chain_start = datetime(_chain_day.year, _chain_day.month, _chain_day.day,
                        6, 0, tzinfo=timezone.utc)
_chain_ids = []
for _i in range(4):
    _at = (_chain_start + timedelta(minutes=POST_MIN_INTERVAL_MIN * _i)).isoformat()
    _rid = db.insert_pending(_base_ev(dedup_hash=f"chain{_i}", date=_chain_day.isoformat(),
                                       time="10:00", post_at=_at))
    _chain_ids.append(_rid)
_taken2 = scheduling._taken_slots()
_next_free = (_chain_start + timedelta(minutes=POST_MIN_INTERVAL_MIN * 4))
check(_next_free.strftime("%Y-%m-%dT%H:%M") not in _taken2,
      "the grid point exactly one interval past a chain of same-spaced pending posts stays free")


print(f"\n{ok} checks passed.")
