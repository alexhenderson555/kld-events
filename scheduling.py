"""
Slot picker for auto-queuing new events.

Instead of "publish 120 minutes from now" (which lands at random ragged times,
sometimes at night), a fresh event is queued to the next ROUND hour that is:
  · in the future,
  · outside quiet hours (daytime, Kaliningrad local),
  · not already taken by another pending/scheduled post.

One post per hour keeps the channel from flooding. Pure/testable: takes `now`
and the list of occupied ISO timestamps, returns a UTC datetime.
"""

import asyncio
import re
from datetime import datetime, timedelta, timezone

import db
from config import (QUIET_START_HOUR, QUIET_END_HOUR, TZ_OFFSET_HOURS,
                    LEAD_DAYS, MIN_LEAD_HOURS, POST_MIN_INTERVAL_MIN,
                    REGION_EXTRA_LEAD_HOURS)

# Guards every "compute a slot, then commit it" critical section across all
# callers (live reader autopilot, the catch-up re-slotter, dead-letter
# recovery) — optimal_slot() itself is synchronous and only reads DB state at
# call time, so two of those callers running as separate asyncio tasks could
# both read the same "free" slot before either had committed its own pick.
# Real incident 2026-09-07: several posts landed on the identical slot because
# two background workers raced this way. Callers must hold this lock for the
# whole span from calling optimal_slot() through db.insert_pending()/
# db.set_post_at() — not just around optimal_slot() itself.
SLOT_LOCK = asyncio.Lock()

# Region towns outside Kaliningrad city itself — getting to one takes actual
# travel, so an event there needs more notice than an in-city one to be
# decidable (real incident: an Edith Piaf show in Светлогорск published with
# only the standard in-city gap, leaving barely enough time to notice, decide,
# and drive out before curtain).
_REGION_TOWNS = (
    "зеленоградск", "светлогорск", "балтийск", "гусев", "черняховск",
    "советск", "неман", "пионерский", "янтарный", "полесск", "мамоново",
    "правдинск", "гвардейск", "знаменск", "куршская коса", "отрадное",
    "багратионовск", "нестеров", "озёрск", "славск",
)


def _min_lead_hours(ev: dict) -> int:
    place = (ev.get("place") or "").lower()
    if any(town in place for town in _REGION_TOWNS):
        return MIN_LEAD_HOURS + REGION_EXTRA_LEAD_HOURS
    return MIN_LEAD_HOURS

KLD = timedelta(hours=TZ_OFFSET_HOURS)

# Soft preference for WHEN in the day a category reads best (Kaliningrad local
# hours). Tried first; if that band is full the slot falls back to any daytime.
_EVENING = (17, 23)
_DAYTIME = (10, 18)
_CAT_PREF = {
    "вечеринка/бар": _EVENING, "концерт/музыка": _EVENING, "стендап/комедия": _EVENING,
    "танцы": _EVENING, "квиз": _EVENING, "киноклуб": _EVENING,
    "детское": _DAYTIME, "экскурсия": _DAYTIME, "ярмарка/маркет": _DAYTIME,
    "выставка": _DAYTIME, "спорт/актив": _DAYTIME, "лекция/мастер-класс": _DAYTIME,
}


def _in_quiet(local_hour: int) -> bool:
    if QUIET_START_HOUR <= QUIET_END_HOUR:
        return QUIET_START_HOUR <= local_hour < QUIET_END_HOUR
    return local_hour >= QUIET_START_HOUR or local_hour < QUIET_END_HOUR  # wraps midnight


def _next_non_quiet(dt: datetime) -> datetime:
    """Nudge dt forward (15-min steps) to the next moment outside quiet hours.
    The true last-resort fallback — used only when even a 60-day forward scan
    found nothing, which should never happen in practice, but an unvalidated
    raw timestamp landing at 03:00 is worse than a slightly-off degenerate
    one that's at least not in the middle of the night."""
    cur = dt.replace(second=0, microsecond=0)
    cur += timedelta(minutes=(15 - cur.minute % 15) % 15)
    for _ in range(4 * 24):  # at most 24h of 15-min steps
        if not _in_quiet((cur + KLD).hour):
            return cur
        cur += timedelta(minutes=15)
    return cur  # shouldn't happen — quiet hours can't cover a full day

SLOT_MIN = 30  # posting cadence: one event per half-hour slot
# how far around a candidate slot to check for a same-category neighbor, when
# avoiding back-to-back same-category posts (e.g. several padel posts in a row)
CATEGORY_SPACING_MIN = 90
# same, but for the same VENUE — a heavy source (one yoga studio posting daily
# classes) shouldn't flood the feed with back-to-back posts about one place.
PLACE_SPACING_MIN = 180
# never more than this many posts about the same place on the same local day,
# no matter how many that source actually sent — the rest wait for a later day.
PLACE_DAILY_CAP = 3


def _place_key(place: str | None) -> str | None:
    """Light normalization for grouping "same venue" — the venue name is
    reliably the part before the first comma ("Йога-дом ФАВОР, А. Невского
    36Б" / "Йога-дом ФАВОР" both -> "йога-дом фавор"); good enough without
    pulling in reader.py's full place-matching (would be a circular import,
    reader.py already imports this module)."""
    if not place:
        return None
    key = place.split(",")[0].strip().lower()
    return key or None


def _taken_slots() -> set[str]:
    """UTC 'YYYY-MM-DDTHH:MM' 15-min-grid keys already claimed by a
    pending/scheduled post — including every grid point within
    POST_MIN_INTERVAL_MIN AFTER it, not just its own exact slot.

    Before 2026-08-29 this only blocked the literal slot a post already
    occupied, so a burst of events arriving close together (a source posting
    several at once is routine) could still all land within one throttle
    window — post_at values that all become "due" simultaneously, with the
    live scheduler only actually firing one per POST_MIN_INTERVAL_MIN. The
    rest then just sit as an ever-growing "overdue" backlog rather than
    reflecting a real future slot. Blocking the whole forward window keeps
    every assigned post_at meaningfully spaced against real throughput.

    Forward-only is deliberate, not an oversight: it's what makes a chain of
    assignments tile EXACTLY at POST_MIN_INTERVAL_MIN apart with zero gaps
    (each slot's block ends exactly where the next one may begin). A
    same-day symmetric (before AND after) version was tried and reverted
    within the hour — for a chain already spaced close to the interval, each
    entry's backward extension overlaps the previous entry's forward one, and
    the union of a whole day's worth of overlapping windows collapses into
    ONE solid blocked span with no free grid point anywhere in it, forcing
    every new slot into the emergency overflow path at once (real incident:
    a bulk reschedule went from 'occasional 15-30min gap before a
    manually-scheduled post' — real but minor — to 'nothing can be scheduled
    for the entire day' — much worse).

    That said, a NEW autopilot slot landing just before an explicit
    'scheduled' post (real complaint: several 15-30min gaps right before
    manually-timed posts) is worth actually closing, since 'scheduled' rows
    are comparatively sparse and never form the tight back-to-back chains
    that caused the collapse above — only THOSE get the symmetric (before
    AND after) treatment; 'pending' rows stay forward-only so autopilot-vs-
    autopilot chaining still tiles cleanly with no self-inflicted gaps."""
    taken = set()
    for ev in db.list_scheduled_posts(300):
        if ev.get("post_at"):
            try:
                dt = datetime.fromisoformat(ev["post_at"]).astimezone(timezone.utc)
            except Exception:
                continue
            start = (dt - timedelta(minutes=POST_MIN_INTERVAL_MIN)
                     if ev["status"] == "scheduled" else dt)
            end = dt + timedelta(minutes=POST_MIN_INTERVAL_MIN)
            cur = start
            while cur < end:
                taken.add(cur.strftime("%Y-%m-%dT%H:%M"))
                cur += timedelta(minutes=15)
    return taken


def _taken_categories() -> dict:
    """UTC slot key -> category, for the same rows _taken_slots looks at — lets
    an urgent (limited-slots) placement avoid landing right next to another
    post of the SAME category (a few padel posts in a row reads as spammy)."""
    cats = {}
    for ev in db.list_scheduled_posts(300):
        if ev.get("post_at"):
            try:
                dt = datetime.fromisoformat(ev["post_at"]).astimezone(timezone.utc)
                cats[dt.strftime("%Y-%m-%dT%H:%M")] = ev.get("category")
            except Exception:
                pass
    return cats


def _category_crowded(cur: datetime, category: str | None, taken_cats: dict) -> bool:
    if not category:
        return False
    steps = int(CATEGORY_SPACING_MIN / 15)
    for i in range(-steps, steps + 1):
        key = (cur + timedelta(minutes=15 * i)).strftime("%Y-%m-%dT%H:%M")
        if taken_cats.get(key) == category:
            return True
    return False


def _taken_places() -> dict:
    """UTC slot key -> normalized place, for the same rows _taken_slots looks
    at — lets scheduling avoid landing a post right next to another post
    about the SAME venue (a busy yoga studio posting daily otherwise floods
    the feed with back-to-back yoga)."""
    places = {}
    for ev in db.list_scheduled_posts(300):
        if ev.get("post_at"):
            try:
                dt = datetime.fromisoformat(ev["post_at"]).astimezone(timezone.utc)
                places[dt.strftime("%Y-%m-%dT%H:%M")] = _place_key(ev.get("place"))
            except Exception:
                pass
    return places


def _place_crowded(cur: datetime, place_key: str | None, taken_places: dict) -> bool:
    if not place_key:
        return False
    steps = int(PLACE_SPACING_MIN / 15)
    for i in range(-steps, steps + 1):
        key = (cur + timedelta(minutes=15 * i)).strftime("%Y-%m-%dT%H:%M")
        if taken_places.get(key) == place_key:
            return True
    return False


def _place_day_counts(place_key: str | None) -> dict:
    """local calendar date -> how many live posts about this place are
    already pending/scheduled/posted that day — enforces PLACE_DAILY_CAP."""
    counts = {}
    if not place_key:
        return counts
    for ev in db.list_active(300):
        if _place_key(ev.get("place")) != place_key or not ev.get("date"):
            continue
        counts[ev["date"]] = counts.get(ev["date"], 0) + 1
    return counts


def _place_day_full(event_day: str | None, day_counts: dict) -> bool:
    """event_day is the EVENT's own date (what _place_day_counts is keyed by)
    — not the candidate post slot's date. Those differ whenever a post goes
    out ahead of its event (the normal case, up to LEAD_DAYS early), which is
    what made this cap compare the wrong day and effectively never trigger."""
    return bool(event_day) and day_counts.get(event_day, 0) >= PLACE_DAILY_CAP


def next_free_slot(now: datetime | None = None) -> datetime:
    """Next round half-hour daytime slot (UTC) free of other posts. Searches up
    to 14 days ahead; falls back to now+30m if somehow everything is packed."""
    now = now or datetime.now(timezone.utc)
    taken = _taken_slots()
    # start at the next :00/:30 boundary strictly after now
    cur = now.replace(minute=0, second=0, microsecond=0)
    while cur <= now:
        cur += timedelta(minutes=SLOT_MIN)
    steps = int(24 * 60 / SLOT_MIN) * 14
    for _ in range(steps):
        local_hour = (cur + KLD).hour
        key = cur.strftime("%Y-%m-%dT%H:%M")
        if not _in_quiet(local_hour) and key not in taken:
            return cur
        cur += timedelta(minutes=SLOT_MIN)
    return now.replace(second=0, microsecond=0) + timedelta(minutes=SLOT_MIN)


def _start_utc(ev: dict) -> datetime | None:
    """Event start as a UTC datetime. Time defaults to 23:59 local when unknown,
    so a timeless event can still be announced any time on its own day."""
    d = ev.get("date")
    if not d:
        return None
    t = ev.get("time") or "23:59"
    try:
        hh, mm = (t.split(":") + ["00"])[:2]
        local = datetime.fromisoformat(d).replace(hour=int(hh), minute=int(mm),
                                                   second=0, microsecond=0)
    except Exception:
        try:
            local = datetime.fromisoformat(d).replace(hour=23, minute=59)
        except Exception:
            return None
    return (local - KLD).replace(tzinfo=timezone.utc)


_VAGUE_RE = re.compile(
    r"(детал\w*|подробност\w*)\s+(ещё\s+)?(уточня\w*|появ\w*|будут\s+добавлен\w*)"
    r"|след(и|ите)\s+за\s+обновлени\w*",
    re.IGNORECASE,
)


_LISTING_TIME_RE = re.compile(r"(?m)^\s*[⏰🕒].{0,70}\d{1,2}[:.]\d{2}")
_LISTING_META_RE = re.compile(r"^(?:[⏰🕒📅🗓📍💵💰🎫🎟]|\s*(?:стоимость|вход|билеты|купить|регистрация|возраст|адрес|начало|место)\b)", re.I)


_CLINICIAN = (
    r"(?:врач|доктор|онколог|педиатр|кардиолог|дерматолог|стоматолог|гинеколог|"
    r"офтальмолог|окулист|эндокринолог|невролог|уролог|терапевт|хирург|ортопед|"
    r"маммолог|оториноларинголог|отоларинголог|аллерголог|ревматолог|пульмонолог|психиатр)\w*"
)


def medical_service(ev: dict) -> bool:
    """Judge one event title. A source digest may also include public events."""
    name = " ".join((ev.get("title") or ev.get("headline") or "").lower().replace("ё","е").split())
    if re.search(r"\b(?:лекци[яию]|семинар|вебинар|выставк[аиу]|дискуссия|кинопоказ|мастер[- ]класс|концерт|фестиваль|благотворительный сбор|сбор корм[аов]*)\b",name):
        return False
    visit = r"(?:прием(?:ы|а|ов|е)?|консультаци[яиюй]|консультиру\w*|принима\w*)"
    return bool(
        re.search(rf"\b{visit}\b.{{0,42}}\b{_CLINICIAN}\b|\b{_CLINICIAN}\b.{{0,42}}\b{visit}\b",name)
        or re.search(r"\b(?:диспансеризаци[яию]|медосмотр\w*|профосмотр\w*|флюорографи[яию]|маммографи[яию]|"
                     r"медицинск\w+ (?:осмотр|обследовани|консультаци|прием|скрининг)|"
                     r"(?:обследовани[еяй]|скрининг|проверк[аи]|диагностик[аи]) (?:репродуктивного |женского |мужского )?"
                     r"(?:здоровья|зрения|слуха|родинок|сердца|на рак|на вич)|"
                     r"прием у (?:детского )?специалиста в (?:поликлинике|больнице))",name)
    )


def listing_lacks_description(ev: dict) -> bool:
    """Detect timetable entries whose own block contains only title and logistics."""
    raw = (ev.get("raw_text") or "").replace("\xa0", " ")
    if not ev.get("time") and ev.get("status") != "posted":
        # A weekend teaser does not establish a continuous two-day event.
        if (ev.get("date_end") and ev.get("date_end") != ev.get("date")
                and not _LISTING_TIME_RE.search(raw)):
            if (len(raw) < 280 and re.search(r"напомина[ею]т.{0,60}даблфичер", raw, re.I)):
                return True
            title = " ".join(re.findall(r"\w+", (ev.get("title") or "").casefold()))
            bullets = re.findall(r"(?m)^\s*✅\s*([^\n]+)", raw)
            if len(bullets) >= 3 and len(title)>12 and any(
                    title == " ".join(re.findall(r"\w+", line.casefold())) for line in bullets):
                return True
    if len(_LISTING_TIME_RE.findall(raw)) < 3:
        return False
    title = " ".join(re.findall(r"\w+", (ev.get("title") or "").casefold()))
    for block in re.split(r"\n\s*\n", raw):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines or not _LISTING_TIME_RE.search(block):
            continue
        name = " ".join(re.findall(r"\w+", lines[0].casefold()))
        if len(name) < 10 or not (f" {name} " in f" {title} " or f" {title} " in f" {name} "):
            continue
        return not any(len(re.findall(r"[^\W\d_]+", line)) >= 5 and not _LISTING_META_RE.match(line)
                       for line in lines[1:])
    return False


def thin_single(ev: dict) -> bool:
    """Only auto-scheduling uses this. A short listing can still be useful on a board."""
    copy = (ev.get("body") or ev.get("summary") or "").strip()
    title = " ".join(ev.get(k) or "" for k in ("title", "headline", "place"))
    timeless = re.sub(r"«[^»]*»", "", (ev.get("headline") or "") + " " + copy)
    if re.search(r"\b(?:вчера|сегодня|завтра|послезавтра)\b", timeless, re.I):
        return True
    def words(text):
        return set(re.findall(r"[а-яёa-z]{3,}|\d+", text.casefold()))
    copy = re.sub(r"(?i)https?://\S+|@\w+|\d{1,2}[:.]\d{2}|\d+\s*(?:₽|руб\w*)", "", copy)
    generic = words("пройдёт пройдет состоится приглашаем приходите вас ждёт ждет гостей участников "
                    "можно будет принять участие всех желающих вход свободный бесплатный бесплатно "
                    "запись регистрации подробности ссылке месте друзьями одному компания компанию "
                    "разные различные игры играть играют собираемся собирает приходить")
    return len(words(copy) - words(title) - generic) < 2


def has_details(ev: dict) -> bool:
    """True once an event has a real venue, a real start time, AND the composed
    text doesn't itself admit it's thin. Three failure modes to catch:
    - no place (address never extracted, e.g. a thin digest line before its
      telegra.ph article/duplicate fills it in);
    - no time (source never gave one) — _start_utc() would silently default
      it to 23:59, which used to let a timeless event get slotted "any time
      on its own day"; readers found that misleading, so timeless events now
      stay off the schedule entirely rather than post with a guessed time;
    - a place, but the copy hedges — 'детали уточняются', 'следи за
      обновлениями, детали появятся ближе к делу' — the composer being honest
      about sparse source material, which reads as a non-answer to a reader.
    Either way: stay off the schedule until enrichment (a fuller duplicate, a
    manual edit) actually gives it something to say — never auto-post a
    'come to this, details TBD' announcement."""
    if not ev.get("place") or medical_service(ev) or listing_lacks_description(ev) or thin_single(ev):
        return False
    # An exhibition or an excursion is "open from/until", not "starts at 19:00":
    # requiring a start time threw away exactly the evergreen events a channel
    # with few posts per day needs. Everything else still needs a time.
    timeless_ok = (ev.get("category") or "") in ("выставка", "экскурсия")
    if not ev.get("time") and not timeless_ok:
        return False
    text = f"{ev.get('summary') or ''} {ev.get('body') or ''}"
    if _VAGUE_RE.search(text):
        return False
    return True


def has_ended(ev: dict, now: datetime | None = None) -> bool:
    """True once the event's own start (its multi-day end, if any) is in the
    past — used to stop a queued post from firing as a stale announcement
    after downtime (e.g. the bot was offline past its post_at AND past the
    event itself)."""
    now = now or datetime.now(timezone.utc)
    end_date = ev.get("date_end") or ev.get("date")
    start = _start_utc({**ev, "date": end_date})
    return start is not None and start < now


def one_day_announcement_without_time_is_late(ev: dict, now: datetime) -> bool:
    """A date alone cannot tell us whether a one-day event is still visitable."""
    day = ev.get("date")
    if not day or ev.get("time") or ev.get("date_end") not in (None, "", day):
        return False
    local_day = (now.astimezone(timezone.utc) + KLD).date().isoformat()
    return day <= local_day


_OTHER_SESSIONS_RE = re.compile(
    r"\b(?:другие|дополнительные|ближайшие|все)\s+даты\s*:", re.IGNORECASE,
)


_SEAT_TOGETHER_RE = re.compile(
    r"\b(?:pick|choose|book) your seats? .{0,100}\b(?:together|near us)\b"
    r"|\b(?:ищу компанию|кто (?:со мной|с нами|хочет составить компанию))\b",
    re.IGNORECASE,
)
_WEEKDAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WEEKDAY_TIME_RE = re.compile(
    r"\b(" + "|".join(_WEEKDAY_NAMES) + r")\s*,?\s+(?:at\s+)?\d{1,2}[:.]\d{2}\b",
    re.IGNORECASE,
)

_RU_WEEKDAY_MAP = (
    (re.compile(r"\b(?:понедельник\w*|пн)\b", re.IGNORECASE), 0),
    (re.compile(r"\b(?:вторник\w*|вт)\b", re.IGNORECASE), 1),
    (re.compile(r"\b(?:сред[ауеыо]\w*|ср)\b", re.IGNORECASE), 2),
    (re.compile(r"\b(?:четверг\w*|чт)\b", re.IGNORECASE), 3),
    (re.compile(r"\b(?:пятниц\w*|пт)\b", re.IGNORECASE), 4),
    (re.compile(r"\b(?:суббот\w*|сб)\b", re.IGNORECASE), 5),
    (re.compile(r"\b(?:воскресень\w*|вс)\b", re.IGNORECASE), 6),
)
_RU_MONTHS_GEN = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6,
    "июл": 7, "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
}
_DATE_NUM_RE = re.compile(r"\b(\d{1,2})\.(\d{2})(?:\.(\d{2,4}))?\b")
_DATE_WORD_RE = re.compile(
    r"\b(\d{1,2})\s+(январ\w*|феврал\w*|март\w*|апрел\w*|мая|май|июн\w*|июл\w*|август\w*|сентябр\w*|октябр\w*|ноябр\w*|декабр\w*)\b",
    re.IGNORECASE,
)


def _month_from_word(word: str) -> int | None:
    low = word.lower()
    for stem, num in _RU_MONTHS_GEN.items():
        if low.startswith(stem):
            return num
    return None


def _weekdays_in(fragment: str) -> set[int]:
    return {dow for rx, dow in _RU_WEEKDAY_MAP if rx.search(fragment)}


def has_date_weekday_conflict(ev: dict) -> bool:
    """True when raw_text explicitly pairs the event's calendar date (e.g. '28.11' or
    '28 ноября') with a Russian weekday that disagrees with the real calendar
    (real incident: suho39 wrote '🗓Когда: 28.11 пятница' — 28.11.2026 is Saturday,
    so the Friday game landed in the Saturday afisha)."""
    d_str = ev.get("date")
    raw = ev.get("raw_text") or ""
    if not d_str or not raw:
        return False
    try:
        ev_date = datetime.fromisoformat(d_str).date()
    except ValueError:
        return False
    real_dow = ev_date.weekday()

    for line in raw.splitlines():
        matched_spans: list[tuple[int, int]] = []
        for m in _DATE_NUM_RE.finditer(line):
            day, month = int(m.group(1)), int(m.group(2))
            if day == ev_date.day and month == ev_date.month:
                matched_spans.append(m.span())
        for m in _DATE_WORD_RE.finditer(line):
            day = int(m.group(1))
            month = _month_from_word(m.group(2))
            if day == ev_date.day and month == ev_date.month:
                matched_spans.append(m.span())
        for start_idx, end_idx in matched_spans:
            window = line[max(0, start_idx - 20):min(len(line), end_idx + 20)]
            mentioned = _weekdays_in(window)
            if mentioned and real_dow not in mentioned:
                return True
    return False


def is_personal_gathering(ev: dict) -> bool:
    return bool(ev.get("is_personal_request") or _SEAT_TOGETHER_RE.search(ev.get("raw_text") or ""))


def needs_session_review(ev: dict) -> bool:
    """A concrete session must be confirmed before publishing a multi-date announcement."""
    raw = ev.get("raw_text") or ""
    mentioned = {day.lower() for day in _WEEKDAY_TIME_RE.findall(raw)}
    start = _start_utc(ev)
    conflict = bool(mentioned and start and _WEEKDAY_NAMES[(start + KLD).weekday()] not in mentioned)
    return conflict or has_date_weekday_conflict(ev) or bool(_OTHER_SESSIONS_RE.search(raw)) or db.has_other_session(ev)


def too_late_for_autopost(ev: dict, now: datetime) -> bool:
    if one_day_announcement_without_time_is_late(ev, now):
        return True
    end = ev.get("date_end")
    if end and end != ev.get("date"):
        return end <= (now.astimezone(timezone.utc) + KLD).date().isoformat()
    if not ev.get("time"):
        return False
    start = _start_utc(ev)
    return start is not None and start - now < timedelta(hours=_min_lead_hours(ev))


def reg_deadline_passed(ev: dict, now: datetime | None = None) -> bool:
    """True once a separately-named application/registration cutoff (see
    normalizer.Event.reg_deadline) is already in the past — a post that sat
    in the pending queue long enough can otherwise fire AFTER the deadline it
    promotes, inviting people to do something that's no longer possible (real
    incident: a kite contest's post_at landed the day after its own 'apply by'
    date, since LEAD_DAYS is anchored to the EVENT date, not this deadline)."""
    now = now or datetime.now(timezone.utc)
    deadline = ev.get("reg_deadline")
    if not deadline:
        return False
    start = _start_utc({**ev, "date": deadline, "time": "23:59"})
    return start is not None and start < now


_FREE_ENTRY_RE = re.compile(r"свободн|бесплат", re.IGNORECASE)
_PAID_WORD_RE = re.compile(r"платн", re.IGNORECASE)
_AMOUNT_RE = re.compile(r"(\d[\d\s]*)\s*(₽|руб)", re.IGNORECASE)


def _looks_paid(price: str) -> bool:
    """A nonzero amount ('350 ₽'), or the bare word 'платное' with no amount
    at all ('платное (билеты есть)') — both are "this costs money", not just
    the digit-amount case."""
    if _PAID_WORD_RE.search(price):
        return True
    for m in _AMOUNT_RE.finditer(price):
        digits = re.sub(r"\D", "", m.group(1))
        if digits and int(digits) > 0:
            return True
    return False


def price_reg_info_contradicts(ev: dict) -> bool:
    """True when price clearly names a nonzero cost while reg_info claims free
    entry — a reader sees "💰 платное" and "🎫 свободный вход" on adjacent
    lines of the same post (real incident: source said only "🎟 Билеты", and
    extraction fabricated BOTH price='платное (билеты есть)' AND
    reg_info='свободный вход' with nothing in the source backing either).
    Deterministic backstop alongside the normalizer prompt fix — catches it
    even if a future extraction slips past the prompt guard again."""
    price = ev.get("price") or ""
    reg = (ev.get("reg_info") or "").lower()
    if not price or not reg or not _FREE_ENTRY_RE.search(reg):
        return False
    return _looks_paid(price)


def _scan(win_start: datetime, win_end: datetime, taken: set, pref,
          minutes=(0, 30), avoid_category: str | None = None, taken_cats: dict | None = None,
          place_key: str | None = None, taken_places: dict | None = None,
          place_day_counts: dict | None = None, event_day: str | None = None,
          ) -> datetime | None:
    """First free daytime slot in [win_start, win_end] whose minute is in
    `minutes` (primary grid :00/:30; last-resort :15/:45), matching the preferred
    hour band (or any daytime hour if pref is None), not already taken. If
    avoid_category is set, also skips slots too close to another post of that
    same category (soft — only meaningful when taken_cats is provided). If
    place_key is set, also skips slots too close to another post about the
    same venue, and any day already at PLACE_DAILY_CAP for that venue."""
    minutes = set(minutes)
    cur = win_start.replace(second=0, microsecond=0)
    cur += timedelta(minutes=(15 - cur.minute % 15) % 15)   # align to :00/:15/:30/:45
    while cur <= win_end:
        if cur.minute in minutes:
            lh = (cur + KLD).hour
            key = cur.strftime("%Y-%m-%dT%H:%M")
            if (not _in_quiet(lh) and key not in taken
                    and (pref is None or pref[0] <= lh < pref[1])
                    and not (avoid_category and taken_cats is not None
                             and _category_crowded(cur, avoid_category, taken_cats))
                    and not (place_key and place_day_counts is not None
                             and _place_day_full(event_day, place_day_counts))
                    and not (place_key and taken_places is not None
                             and _place_crowded(cur, place_key, taken_places))):
                return cur
        cur += timedelta(minutes=15)
    return None


def optimal_slot(ev: dict, now: datetime | None = None, taken: set | None = None,
                 urgent: bool = False) -> datetime | None:
    """Pick the best UTC slot for one event: inside [start - LEAD_DAYS,
    start - MIN_LEAD_HOURS], preferring the category's time-of-day band, never in
    quiet hours, never on a taken slot. Primary grid is :00/:30; if that's packed
    it falls back to :15/:45. Pass a shared `taken` set to schedule a batch
    collision-free.

    urgent=True (limited_slots events — capacity fills up fast) posts as soon
    as possible instead of waiting toward LEAD_DAYS, while still respecting the
    ≥MIN_LEAD_HOURS gap before the event; it also tries to avoid landing right
    next to another post of the SAME category, so several urgent posts about
    the same niche (e.g. padel) don't stack back-to-back in the feed.

    Returns None when there is truly no POST_MIN_INTERVAL_MIN-respecting slot
    left before the event starts (e.g. a big backlog recovered too close to
    several events' own start times) — callers must treat that as "drop this
    one, don't post it" rather than force it onto an already-taken slot.
    Real incident 2026-09-07: the old fallback force-placed such events onto
    a slot someone else already had, so several posts went out back-to-back
    instead of ≥POST_MIN_INTERVAL_MIN apart — strict spacing matters more
    than posting every single recovered item."""
    now = now or datetime.now(timezone.utc)
    taken = taken if taken is not None else _taken_slots()
    buf = now + timedelta(minutes=10)
    # Round up to the next 15-min mark — every `_scan()` call below does this
    # internally for slots it finds, but when EVERY scan in a window comes up
    # empty (packed day), the code falls through to raw buf/win_start as a
    # last resort. Left unrounded, that's `now` with full second/microsecond
    # precision, landing post_at at whatever odd moment the code happened to
    # run — observed as posts going out at random-looking times instead of
    # the :00/:15/:30/:45 grid everything else uses.
    buf += timedelta(minutes=(15 - buf.minute % 15) % 15) - timedelta(
        seconds=buf.second, microseconds=buf.microsecond)
    start = _start_utc(ev)
    HALF = (15, 45)
    category = ev.get("category")
    place_key = _place_key(ev.get("place"))
    taken_cats = _taken_categories() if urgent else None
    taken_places = _taken_places() if place_key else None
    place_day_counts = _place_day_counts(place_key) if place_key else None
    pk = dict(place_key=place_key, taken_places=taken_places,
              place_day_counts=place_day_counts, event_day=ev.get("date"))
    # Absolute last resort when EVERY scan above found nothing inside the
    # intended window (e.g. a backlog bigger than the window can hold at
    # POST_MIN_INTERVAL_MIN spacing — real incident 2026-08-29: reschedule.py
    # handling 118 candidates at once overflowed LEAD_DAYS windows and fell
    # through to raw `win_start`/`buf`, which are NOT quiet-hours-checked —
    # posts landed at 01:00/03:45/06:30). Extend the search arbitrarily far
    # forward (still honoring quiet hours/taken) instead of returning an
    # unvalidated timestamp — a post landing later than its ideal window is
    # fine; a post landing in the middle of the night on-schedule is not.
    def _overflow(after: datetime, cap: datetime | None = None) -> datetime | None:
        """cap, when given (the event's own start), stops this from ever
        returning a slot AFTER the event already happened — a post announcing
        something that's already over is worse than one that's late or in
        quiet hours or too close to another post. Real incident 2026-08-29:
        a dense near-term queue left several same-day events with no free
        grid slot before their own start, and the uncapped version of this
        function happily scanned 60 days forward and returned dates for
        SAME-DAY events landing two weeks later — the posts would have gone
        out promoting events long since finished.

        Returns None (give up on this event entirely) when there is no
        POST_MIN_INTERVAL_MIN-respecting slot before `cap` at all — strict
        spacing is non-negotiable, so "no room" means "don't post", not
        "post anyway and violate the interval" (real incident 2026-09-07:
        force-placing onto an already-taken slot instead of giving up put
        several posts out back-to-back)."""
        far = after + timedelta(days=60)
        if cap is not None:
            far = min(far, cap)
        slot = (_scan(after, far, taken, None, (0,))
                or _scan(after, far, taken, None, (30,))
                or _scan(after, far, taken, None, HALF))
        if slot:
            return slot
        if cap is not None and after >= far:
            return None  # no free, interval-respecting grid point before the event — skip it
        return _next_non_quiet(after)  # 60 days solid-booked is absurd,
        # but even giving up must not land in quiet hours

    if start is None:                          # no date → just the next free slot
        end = buf + timedelta(days=14)
        slot = (_scan(buf, end, taken, None, (0,), **pk)
                or _scan(buf, end, taken, None, (30,), **pk)
                or _scan(buf, end, taken, None, HALF, **pk) or _overflow(buf))
    else:
        win_end = start - timedelta(hours=_min_lead_hours(ev))   # ≥MIN_LEAD_HOURS before the event
        win_start = buf if urgent else max(buf, start - timedelta(days=LEAD_DAYS))
        if win_end < win_start:
            # Too soon to honour MIN_LEAD_HOURS at all — a post with less than
            # that much notice is close to useless (real incident 2026-09-07:
            # a post went out just 45 min before its own event). Previously
            # this fell back to "post as early as possible, down to 15 min
            # before start" instead; strict lead time now wins over posting
            # something rather than nothing.
            return None
        else:
            pref = _CAT_PREF.get(category)
            if urgent:
                # prefer earliest slot avoiding same-category/same-place crowding;
                # fall back to ignoring those rather than delay the post further
                slot = (_scan(win_start, win_end, taken, None, (0,), category, taken_cats, **pk)
                        or _scan(win_start, win_end, taken, None, (30,), category, taken_cats, **pk)
                        or _scan(win_start, win_end, taken, None, (0,))
                        or _scan(win_start, win_end, taken, None, (30,))
                        or _scan(win_start, win_end, taken, None, HALF)
                        or _overflow(win_start, cap=start))
            else:
                slot = (_scan(win_start, win_end, taken, pref, (0,), **pk)
                        or _scan(win_start, win_end, taken, pref, (30,), **pk)
                        or _scan(win_start, win_end, taken, None, (0,), **pk)
                        or _scan(win_start, win_end, taken, None, (30,), **pk)
                        or _scan(win_start, win_end, taken, None, HALF, **pk)  # last resort :15/:45
                        or _scan(win_start, win_end, taken, None, (0,))   # give up on place/category
                        or _scan(win_start, win_end, taken, None, (30,))  # crowding, not on a slot
                        or _scan(win_start, win_end, taken, None, HALF)
                        or _overflow(win_start, cap=start))
    if slot is None:
        return None
    # Block the FULL forward POST_MIN_INTERVAL_MIN window from this slot, not
    # just its own exact grid point — matching _taken_slots()'s semantics for
    # existing DB rows. Real incident 2026-09-07: when several NEW events are
    # slotted in the same batch via a shared `taken` set (dead-letter
    # recovery, reschedule.py), adding only the exact minute let the very
    # next event land just 15 min later instead of the required 150 —
    # several posts landed almost back-to-back despite going through this
    # same collision-avoidance path.
    cur = slot
    block_end = slot + timedelta(minutes=POST_MIN_INTERVAL_MIN)
    while cur < block_end:
        taken.add(cur.strftime("%Y-%m-%dT%H:%M"))
        cur += timedelta(minutes=15)
    return slot
