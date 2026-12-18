"""
The READER: your user account (userbot) listening to the private source chats.

Because *you* are a member of those chats, this session sees their posts the
same way you do — private or public makes no difference. It never posts,
forwards, or joins anything: read-only by design (low ban risk).

Flow per new post: normalize via LLM -> dedup -> insert as pending ->
push the row id onto a queue the moderator drains.
"""

import asyncio
import random
import re
from collections import deque
from datetime import datetime, timedelta, timezone

from telethon import TelegramClient, events, utils, errors
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.types import PeerChannel

import config
import db
import llm
import taste
import scheduling
import programme
import venues
from config import (API_ID, API_HASH, MEDIA_DIR,
                    load_sources, telethon_proxy, HORIZON_DAYS, AUTOPILOT_MIN,
                    AUTO_JOIN, AUTO_JOIN_CAP, AUTO_REJECT_GRAND, TZ_OFFSET_HOURS,
                    source_chat, source_topic, source_label, PUBLISH_CHANNEL)
from normalizer import normalize_all_chunked
import telegraph

MAX_TG_LINKS = 12  # per digest post — cap LLM calls on 15-19-link aggregator digests

# Serializes dedup-check -> compose -> insert per event. Without this, two
# sources posting the SAME event seconds apart (e.g. a channel and its own
# linked discussion group) can both pass the duplicate check concurrently —
# each one's compose() call yields to the event loop long enough for the
# other to run its own check before either has inserted, so neither ever sees
# the other's row (real incident: a chess event duplicated on the map from
# @RepChessKld + @repchesskldchat, 5 seconds apart). Compose still costs an
# LLM call either way; this only adds a short wait when two posts land in the
# same instant, which is rare.
_insert_lock = asyncio.Lock()


# Cheap pre-filter so we don't spend an LLM call on every "привет, как дела"
# in busy chats. An announcement almost always carries a time, a date, or a
# gathering word — pass if any of those show up; the LLM makes the final call.
_TIME_RE = re.compile(r"\b\d{1,2}[:.]\d{2}\b")
_DATE_RE = re.compile(
    r"\b\d{1,2}[./]\d{1,2}\b|\b\d{1,2}\s?(янв|фев|мар|апр|ма[йя]|июн|июл|авг|сен|окт|ноя|дек)",
    re.IGNORECASE,
)
_KEYWORDS = re.compile(
    r"сегодня|завтра|послезавтра|в (пн|вт|ср|чт|пт|сб|вс|понедельник|вторник|сред|"
    r"четверг|пятниц|суббот|воскресен)|сбор|встреч|приход|ждём|ждем|игротек|"
    r"турнир|вечеринк|концерт|квиз|лекци|мастер-класс|митап|клуб|выезд|поход|"
    r"экскурс|регистрац|начало в|вход|бесплатн|18\+|21\+",
    re.IGNORECASE,
)

# A few sources each post a separate announcement per individual class/court/
# event within one broader activity — every one of them legitimately "an
# event" on its own, but the volume made the CHANNEL FEED look like it only
# posts that one topic. Capped by PUBLISH day (not event day, deliberately) —
# that's the axis that actually floods a reader's feed; missing an occasional
# occurrence is an accepted tradeoff. (name, matcher(ev)->bool, daily cap)
def _topic_match_title(pattern: re.Pattern):
    return lambda ev: bool(pattern.search(ev.get("title") or ""))


def _topic_match_source(source: str):
    src = source.lstrip("@").lower()
    return lambda ev: (ev.get("source") or "").lstrip("@").lower() == src


def _topic_match_place(needle: str):
    n = needle.lower()
    return lambda ev: n in (ev.get("place") or "").lower()


_TOPIC_CAPS = [
    ("йога", _topic_match_title(re.compile(r"йог", re.IGNORECASE)), 1),
    ("падел", _topic_match_title(re.compile(r"падел", re.IGNORECASE)), 1),
    ("эхомару", _topic_match_title(re.compile(r"эхомару|echomaru", re.IGNORECASE)), 2),
    # favorcenter posts a separate announcement per individual class (yoga,
    # kids' art therapy, a movement class, ...) — the title-regex caps above
    # only catch the ones that literally say "йога", so this channel still
    # flooded the feed under other class names. Real incident: 3 same-day
    # posts — "Детская арт-терапия", "Йога-терапия: коррекция осанки", "Ритм
    # и Движение" — only the middle one contains "йог". Capped by SOURCE
    # instead of by title keyword to actually catch all of them.
    ("favorcenter", _topic_match_source("favorcenter"), 2),
    # NAMASTE studio's own classes (source namaste39shahmatnaya) AND
    # favorcenter's classes that happen to run at the same venue both read as
    # "yet another NAMASTE post" to a reader regardless of which account
    # posted them — matched by PLACE (covers both sources) rather than by
    # source, capped at 1/day so the venue doesn't double up same-day.
    ("namaste", _topic_match_place("namaste"), 1),
]


def _day_bounds(local_day: str) -> tuple[str, str] | None:
    try:
        d = datetime.fromisoformat(local_day).date()
    except ValueError:
        return None
    return (d - timedelta(days=1)).isoformat(), (d + timedelta(days=2)).isoformat()


def _topic_publish_day_count(matcher, local_day: str) -> int:
    bounds = _day_bounds(local_day)
    if not bounds:
        return 0
    with db.closing(db._conn()) as c:
        rows = c.execute(
            "SELECT title, source, place, post_at FROM events WHERE status IN ('pending','scheduled','posted') "
            "AND post_at IS NOT NULL AND post_at >= ? AND post_at < ?",
            bounds,
        ).fetchall()
    n = 0
    for r in rows:
        if not matcher(dict(r)):
            continue
        try:
            if (datetime.fromisoformat(r["post_at"]) + timedelta(hours=TZ_OFFSET_HOURS)).date().isoformat() == local_day:
                n += 1
        except Exception:
            pass
    return n


def _topic_posted_today_count(matcher, local_day: str) -> int:
    """Same cap check as _topic_publish_day_count, but against the REAL send
    day (posted_at), not the planned one (post_at). The two drift apart once
    the real-time publish throttle (≤1/150min) backs up: an event planned for
    one day can actually go out on a different, later day, so a cap that only
    ever looks at planned post_at can be satisfied on paper while the same
    topic still lands twice on one real calendar day. Called right before an
    auto-window publish fires, as the last-line backstop the planning-time
    check can't provide by itself."""
    bounds = _day_bounds(local_day)
    if not bounds:
        return 0
    with db.closing(db._conn()) as c:
        rows = c.execute(
            "SELECT title, source, place, posted_at FROM events "
            "WHERE status = 'posted' AND posted_at IS NOT NULL AND posted_at >= ? AND posted_at < ?",
            bounds,
        ).fetchall()
    n = 0
    for r in rows:
        if not matcher(dict(r)):
            continue
        try:
            if (datetime.fromisoformat(r["posted_at"]) + timedelta(hours=TZ_OFFSET_HOURS)).date().isoformat() == local_day:
                n += 1
        except Exception:
            pass
    return n


def _text_with_entity_links(text: str, entities) -> str:
    """Append hidden Telegram hyperlink URLs (MessageEntityTextUrl, e.g. 'билеты на сайте'
    with an embedded URL) so the LLM normalizer sees them instead of losing the link."""
    if not text or not entities:
        return text
    raw_u16 = text.encode("utf-16-le")
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for ent in entities:
        url = (getattr(ent, "url", None) or "").strip()
        if not url or url in text or url in seen:
            continue
        seen.add(url)
        off = getattr(ent, "offset", 0) or 0
        length = getattr(ent, "length", 0) or 0
        anchor = raw_u16[off * 2:(off + length) * 2].decode("utf-16-le", errors="ignore").strip()
        found.append((anchor or "ссылка", url))
    if not found:
        return text
    extra = "\n".join(f"- {anchor}: {url}" for anchor, url in found)
    return f"{text}\n\nСсылки в тексте:\n{extra}"


def _looks_like_event(text: str) -> bool:
    return bool(_TIME_RE.search(text) or _DATE_RE.search(text) or _KEYWORDS.search(text))


def _norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "").lower()).strip()


# venue/filler words + street noise stripped so "Сигнал" and "Арт-пространство
# Сигнал, Леонова 22" reduce to the same core token {"сигнал"}
_VENUE_NOISE = re.compile(
    r"\b(арт[- ]?пространство|пространство|бар|паб|клуб|кафе|антикафе|ресторан|"
    r"лофт|студия|центр|музей|библиотека|ул\.?|улица|проспект|пр-?т|площадь|пл\.?|"
    r"дом|наб\.?|набережная|переулок|пер\.?)\b", re.IGNORECASE)
_STOP = {"и", "в", "на", "по", "за", "the", "a"}


def _place_core(place: str | None) -> set:
    p = _VENUE_NOISE.sub(" ", _norm(place))
    p = re.sub(r"[^\w\s]", " ", p)          # drop punctuation
    p = re.sub(r"\d+", " ", p)              # drop street numbers
    return {w for w in p.split() if len(w) > 2 and w not in _STOP}


def _venue_name_core(place: str | None) -> set:
    """Core words of the VENUE NAME only (the part before the first comma). Two
    different venues in one building share the street address ('ул. Карла Маркса, 18'),
    which must not make them the same place: a chess evening at «Коммуналка» was
    swallowed as a duplicate of a kids' drawing class at «Пармезан», same address and
    hour. Falls back to the whole string when the name part is empty."""
    return _place_core((place or "").split(",")[0]) or _place_core(place)


def _title_core(title: str | None) -> set:
    t = re.sub(r"[^\w\s]", " ", _norm(title))
    return {w for w in t.split() if len(w) > 3 and w not in _STOP}


def _stem(w: str, n: int = 5) -> str:
    return w[:n] if len(w) > n else w


# How far apart two reported start times can be and still count as
# "compatible" for the venue+time same-day fallback in _find_duplicate.
# Different sources describing the SAME meetup routinely disagree on the
# exact time by an hour or two (real incident: an English-speaking club's
# AI-discussion night posted by two different channels as 16:00 and 18:00 —
# same event, same venue, same day, same distinctive title phrase in two
# languages, but the old exact-time-or-missing check rejected it before ever
# comparing venue). A flat 3h window is generous enough to catch that without
# needing venue+title to ALSO agree (they still both gate this branch).
VENUE_TIME_TOLERANCE_MIN = 180


def _time_close(t1: str, t2: str, tol_min: int = VENUE_TIME_TOLERANCE_MIN) -> bool:
    """True if both are HH:MM and within tol_min minutes of each other."""
    try:
        h1, m1 = (int(x) for x in t1.split(":", 1))
        h2, m2 = (int(x) for x in t2.split(":", 1))
    except (ValueError, AttributeError):
        return False
    return abs((h1 * 60 + m1) - (h2 * 60 + m2)) <= tol_min


def _venue_words(title_words: set, *place_word_sets: set) -> set:
    """Which of title_words are just the venue name creeping in — Russian case
    endings mean a straight set match misses this ("Сигнал" in place vs
    "Сигнале" in title), so compare by a short prefix stem instead of exact
    equality. Real incident: a chess event's photo kept landing on unrelated
    posts hosted at the same venue because the venue name plus one more word
    looked like a >=2-word "same event" match."""
    place_words = set().union(*place_word_sets) if place_word_sets else set()
    return {w for w in title_words if any(_stem(w) == _stem(p) for p in place_words)}


# generic event-type words — too common to signal "same event" on their own
# (two different concerts at 19:00 both contain "концерт"); used to keep the
# same-time dedup rule from falsely merging distinct events.
_GENERIC = {
    "концерт", "вечеринка", "вечер", "музыка", "показ", "встреча", "клуб",
    "лекция", "выставка", "экскурсия", "квиз", "стендап", "танцы", "ярмарка",
    "маркет", "фестиваль", "праздник", "спектакль", "программа", "кино",
    "кинопоказ", "тренировка", "прогулка", "семинар", "игротека", "концерты",
    "мастеркласс", "открытие", "презентация", "вечера", "гуляем",
    # "мастер-класс" tokenizes as TWO words ("мастер", "класс") once punctuation
    # is stripped — the smashed-together "мастеркласс" above never actually
    # occurs in real text, so it never caught this. Real incident: one stock
    # workshop photo kept landing on four unrelated one-off classes (painting,
    # coffee still-life, a kids' Picasso session, a maritime exhibition) purely
    # because they all say "мастер-класс «X»".
    "мастер", "класс",
    # the region/city name itself is ubiquitous and non-distinguishing in a
    # Kaliningrad-only channel — real incident: a drift-racing post and an
    # unrelated food tour matched only on "калининградской области".
    "калининградской", "калининградская", "калининграде", "калининград",
    "области", "область", "региона", "регион", "региональный",
    # "музей"/"музее" alone is a venue-TYPE word, not a specific venue —
    # _venue_words only strips words that also appear in the `place` field,
    # but different sources often describe the SAME big venue complex at
    # different granularity (a hall/wing name vs. the complex's own street
    # address), so neither event's `place` field contains the shared "музей"
    # wording and it slips past that filter. Real incident: an unrelated Navy
    # Day event's photo landed on a Baltic-amber lecture because both titles
    # said "...в Музее Мирового Океана" while their `place` fields (a specific
    # embankment address vs. a specific hall name) shared nothing.
    "музей", "музея", "музее", "музеем", "музеи", "музеев",
    # Same failure mode is generic to any venue-TYPE noun, not just "музей" —
    # added proactively rather than waiting for each to cause its own
    # incident, since multi-hall/multi-space venues under these categories
    # (theatres, cultural centres, galleries, libraries, cathedrals, forts —
    # Kaliningrad has several of each) are exactly the case where `place`
    # granularity mismatches between sources.
    "театр", "театра", "театре",
    "центр", "центра", "центре",
    "дворец", "дворца", "дворце",
    "галерея", "галереи", "галерею",
    "библиотека", "библиотеки", "библиотеке", "библиотеку",
    "собор", "собора", "соборе",
    "крепость", "крепости",
    "стадион", "стадиона", "стадионе",
    "планетарий", "планетария", "планетарии",
    "зоопарк", "зоопарка", "зоопарке",
    # "день рождения" (birthday) is a common OCCASION phrase, not a specific
    # recurring event — real incident: 4 completely unrelated birthday
    # celebrations at 4 different venues (a park, a clinic, a bar, an animal
    # shelter) all shared "день"+"рождения" as their only 2 non-generic words
    # and one photo landed on all of them.
    "день", "дня", "дню", "рождение", "рождения", "рождению",
    # "открытый микрофон" (open mic) is a common EVENT-FORMAT name, not a
    # specific recurring show — any comedy venue can host one. Real incident:
    # "Открытый микрофон в баре «Грецкий»" borrowed a stand-up club
    # (Локация)'s photo purely because both titles say "открытый микрофон" —
    # co-hosting the same format is not the same recurring event, same
    # failure shape as "день рождения" above.
    "открытый", "открытая", "открытое", "микрофон", "микрофона",
}


_CANCEL_RE = re.compile(
    r"отмен[её]н\w*|отменя\w+|отмена\s+(?:мероприяти|событи|концерт|встреч|занят|спектакл)\w*",
    re.IGNORECASE)


def intake_skip_reason(ev: dict, now: datetime | None = None) -> str | None:
    """The cheap intake gates that on_new_post applies inline, as one function so
    batch ingestion (catchup.py) cannot skip them: horizon, grand, other city,
    personal ads, nearly full, already past, cancellation notices."""
    local_now = (now or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=TZ_OFFSET_HOURS)))
    if ev.get("date"):
        horizon = (local_now.date() + timedelta(days=HORIZON_DAYS)).isoformat()
        if ev["date"] > horizon:
            return "за горизонтом"
    if scheduling.medical_service(ev):
        return "медицинский приём или обследование"
    if programme.online_release(ev):
        return "онлайн-релиз"
    if AUTO_REJECT_GRAND and ev.get("is_grand"):
        return "гранд"
    if not ev.get("in_city"):
        return "не наш город"
    if scheduling.is_personal_gathering(ev):
        return "личный сбор компании"
    if ev.get("almost_full"):
        return "почти нет мест"
    if ev.get("date"):
        today = local_now.date().isoformat()
        if (ev.get("date_end") or ev["date"]) < today:
            return "прошедшее"
        if ev["date"] == today and not ev.get("date_end") and ev.get("time"):
            now_local = local_now.strftime("%H:%M")
            if ev["time"] < now_local:
                return "сегодня уже прошло"
    if _CANCEL_RE.search(ev.get("raw_text") or ""):
        return "отмена"
    return None


def _find_duplicate(ev: dict, exclude_id: int | None = None) -> dict | None:
    """Return the existing event this one duplicates, or None.

    Scans events whose [date, date_end] span OVERLAPS this one's — not just an
    exact `date` match — so a multi-day exhibition reported with a different
    perceived start date by another source is still checked against the
    existing row (an exact-date lookup would miss it entirely).

    Match rules, strongest first:
      1. ≥2 shared distinctive title words anywhere in the overlapping range
         (catches aggregators wording the same thing differently).
      2. Same exact calendar day + identical start time + a shared distinctive
         title word.
      3. Same exact calendar day + same venue + compatible time (equal or one
         missing). Deliberately scoped to the SAME DAY (not just "overlapping
         range") — a long-running exhibition must not "dup-match" every
         unrelated single-evening event ever held at that venue.
    """
    if not ev.get("date"):
        return None
    t_new = _norm(ev.get("time"))
    pc_new, tc_new = _place_core(ev.get("place")), _title_core(ev.get("title"))
    for other in db.events_overlapping(ev["date"], ev.get("date_end")):
        if exclude_id is not None and other.get("id") == exclude_id:
            continue
        if other.get("dedup_hash") == ev.get("dedup_hash"):
            return other
        # City-only locations and a shared digest URL cannot identify a session.
        tc_other = _title_core(other.get("title"))
        if programme.plain(ev.get("place")) in {"калининград", "калининградская область"} or programme.plain(other.get("place")) in {"калининград", "калининградская область"}:
            if ev["date"]!=other.get("date") or programme.plain(ev.get("title"))!=programme.plain(other.get("title")):
                continue
        if programme.movie(ev) and programme.movie(other) and programme.plain(programme.movie(ev))!=programme.plain(programme.movie(other)):
            continue
        # generic words ("вечер", "концерт"...) don't count toward the match —
        # two different one-off "гастрономический вечер «X»" shows would
        # otherwise share ≥2 generic tokens and get wrongly merged as dupes.
        # Same for the VENUE name itself: two unrelated events both hosted at
        # "Сигнал" often both say so in their title — that's just co-location,
        # not evidence of being the same event, so it shouldn't count either
        # (real incident: a chess event's photo kept landing on unrelated
        # Сигнал posts because "сигнал" + one more word looked like a match).
        shared = tc_new & tc_other
        noise = _GENERIC | _venue_words(shared, pc_new, _place_core(other.get("place")))
        if len(shared - noise) >= 2:
            return other
        same_day = other.get("date") == ev.get("date")
        t_old = _norm(other.get("time"))
        if same_day and t_new and t_old and t_new == t_old and (shared - noise):
            return other
        if not same_day:
            continue  # venue+time fallback only applies within the same day
        vn_new = _venue_name_core(ev.get("place"))
        if not (vn_new and vn_new & _venue_name_core(other.get("place"))):
            continue
        # 2026-08-29: briefly loosened this to "close enough" time (see
        # _time_close) to catch two sources reporting the same meetup 2h
        # apart — but venue alone is too generic a signal on its own for a
        # multi-event-per-day venue (Третьяковка, Локация, Сигнал...): a
        # flat time tolerance without also requiring SOME shared title word
        # produced 60 false-positive pairs scanning the live queue (unrelated
        # shows at the same address). Exact time (or one/both missing) still
        # matches on venue alone, as before; a close-but-not-exact time also
        # needs a shared distinctive title word to corroborate it's really
        # the same event, not just the same building.
        if t_new and t_old:
            if t_new == t_old:
                # Same channel hosting two distinct events in parallel rooms/tables
                # at the same hour (e.g. suho39's "Бункер" vs "Кровь на часовой башне"
                # at 20:00) must not merge into one and overwrite each other's price.
                same_src = (
                    (ev.get("source") or "").lstrip("@").lower()
                    == (other.get("source") or "").lstrip("@").lower()
                )
                if same_src:
                    d_new = tc_new - noise
                    d_old = tc_other - noise
                    if d_new and d_old and not (d_new & d_old):
                        continue
                return other
            if _time_close(t_new, t_old) and (shared - noise):
                return other
            continue
        if (tc_new - noise) and (tc_other - noise) and not (shared - noise):
            continue
        return other
    return None


def _find_photo_for(ev: dict) -> str | None:
    """Borrow a picture for an event that has none of its own — a multi-event
    digest post shares ONE photo across several unrelated events, so slapping
    it onto every split-out event is misleading/repetitive. Look for a past
    occurrence of the SAME recurring event (strong title overlap, same signal
    _find_duplicate uses) that already has a saved photo, any status/date."""
    tc = _title_core(ev.get("title"))
    pc = _place_core(ev.get("place"))
    if not tc:
        return None
    category = ev.get("category")
    for other in db.events_with_media(200):
        # generic words don't count — "Театрально-гастрономический вечер
        # «Чудный отдых»" and "...вечер «Песни о любви»" are different one-off
        # shows that both happen to be a "гастрономический вечер"; matching on
        # that alone wrongly handed one show's photo to the other (real
        # incident — same bug _find_duplicate had, fixed there too).
        # Same for the VENUE name: many unrelated events at "Сигнал" mention
        # it right in the title — that's co-location, not the same event
        # recurring (real incident: a chess event's photo kept landing on
        # unrelated Сигнал posts this way).
        # Category must match too — a genuinely recurring event keeps the
        # same category every time it repeats; a cross-category "match" is a
        # coincidence, not a recurrence (real incident: a one-off padel
        # training session's boilerplate title "Разовая тренировка по паделу
        # с тренерами" shared 2+ words with its own past occurrences, but
        # something in the pool let it slip onto an unrelated stand-up club's
        # photo before this guard).
        if category and other.get("category") != category:
            continue
        # City-only locations and a shared digest URL cannot identify a session.
        tc_other = _title_core(other.get("title"))
        if programme.plain(ev.get("place")) in {"калининград", "калининградская область"} or programme.plain(other.get("place")) in {"калининград", "калининградская область"}:
            if ev["date"]!=other.get("date") or programme.plain(ev.get("title"))!=programme.plain(other.get("title")):
                continue
        if programme.movie(ev) and programme.movie(other) and programme.plain(programme.movie(ev))!=programme.plain(programme.movie(other)):
            continue
        shared = tc & tc_other
        noise = _GENERIC | _venue_words(shared, pc, _place_core(other.get("place")))
        if len(shared - noise) >= 2:
            return other["media_path"]
    return None


_VENUE_PHOTO_POOL = 5  # how many of the venue's past profile photos to cache


async def _venue_avatar_path(client: TelegramClient, place: str | None) -> str | None:
    """Last-resort photo: one of the venue's own channel photos, when neither
    the event's own post nor a similar past occurrence had a picture. About
    half of posts otherwise ship with no image at all — a real cost in a
    visual medium. Picks randomly from a small cached POOL of the venue's past
    profile photos, not always the exact same single image — a channel that's
    changed its avatar a few times over the years usually has several on
    file, and reusing just one made every post about that venue look
    identical (real complaint: same Локация/Favor/Третьяковка logo on post
    after post). Downloaded once per venue, then reused; a venue with only
    one profile photo ever just gets that one every time, same as before.
    Silently gives up on any error (missing venue, private/no photo, API
    hiccup) — a picture-less post is the safe fallback, not a crash."""
    reg = venues.lookup(place)
    tg = reg.get("tg") if reg else None
    if not tg:
        return None
    handle = tg.lstrip("@")
    safe = re.sub(r"[^a-zA-Z0-9_]", "_", handle)
    existing = sorted(MEDIA_DIR.glob(f"venue_{safe}_*.jpg"))
    if existing:
        return str(random.choice(existing))
    try:
        MEDIA_DIR.mkdir(exist_ok=True)
        entity = await client.get_entity(handle)
        photos = await client.get_profile_photos(entity, limit=_VENUE_PHOTO_POOL)
        saved = []
        for i, photo in enumerate(photos):
            path = MEDIA_DIR / f"venue_{safe}_{i}.jpg"
            try:
                if await client.download_media(photo, file=str(path)):
                    saved.append(path)
            except Exception:
                continue
        return str(random.choice(saved)) if saved else None
    except Exception:
        return None


def feed_media(path, raw_text=""):
    """Reject old venue avatars, tiny thumbnails and extreme strips. Never crop posters."""
    if not path or re.search(r"расписание на неделю|афиша на неделю|афиша недели", raw_text or "", re.I):
        return None
    from pathlib import Path
    path = Path(path)
    if path.name.startswith("venue_") or not path.is_file():
        return None
    if path.suffix.lower() in {".mp4", ".mov", ".webm"}:
        return str(path)
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(path) as im:
            w, h = sorted(im.size)
            if w < 320 or h > 2.2 * w:
                return None
            im.verify()
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        return None
    return str(path)


def apply_admission(message, events, source_url):
    if len(events) != 1 or events[0][1] != source_url or re.search(r"расписание на неделю|афиша на неделю", message.message or "", re.I):
        return
    item = events[0][0]
    link = registration_link(message)
    if link and item.get("url") in (None, "", link, source_url):
        item["url"] = link
        if "timepad.ru/event/" in link:
            item["reg_info"] = item.get("reg_info") or "по регистрации"
        elif re.search(r"билет", message.message or "", re.I):
            item["reg_info"] = item.get("reg_info") or "билеты на сайте"


def registration_link(message):
    """Only take one explicitly labelled registration link from a single-event post."""
    from telethon.helpers import add_surrogate, del_surrogate
    text = add_surrogate(message.message or "")
    links = set()
    for entity in message.entities or []:
        url = getattr(entity, "url", "") or ""
        if not re.fullmatch(r"https://[\w.-]+/[^\s<>]+", url, re.I):
            continue
        label = del_surrogate(text[entity.offset:entity.offset + entity.length])
        before = del_surrogate(text[:entity.offset]).split("\n")[-1]
        context = before[-60:] + label
        if re.search(r"регистрац|записаться|запись", context, re.I) and re.fullmatch(
                r"https://(?:[\w-]+\.)*timepad\.ru/event/\d+/?(?:\?[^\s]*)?", url, re.I):
            links.add(url)
        elif (re.fullmatch(r"(?:на )?сайт[еа]?|билеты?|купить билет[ы]?|здесь|по ссылке", label.strip(), re.I)
              and re.search(r"\bбилет\w*\b", context, re.I)
              and not re.search(r"без билет|билет\w* не |отмен|возврат", context, re.I)
              and not re.search(r"^https://(?:[\w-]+\.)?(?:quizplease\.ru|t\.me|vk\.com|vk\.ru)/", url, re.I)):
            links.add(url)
    return links.pop() if len(links) == 1 else None


def _merge_into(existing: dict, ev: dict) -> None:
    """Enrich an existing (not-yet-posted) event with fields the new source has
    and it lacks — fuller details + a photo if it had none. Never overwrites."""
    if existing.get("status") == "posted":
        return
    patch = {}
    # the SAME channel correcting itself (new time, price, date) wins over its old
    # post: a changed time or price must not stay stale just because the first
    # version was already stored. Other sources only fill gaps, as before.
    same_src = (ev.get("source") or "").lstrip("@") == (existing.get("source") or "").lstrip("@")
    if same_src and ev.get("official_chat_announcement") and ev.get("source_url") == existing.get("source_url"):
        patch["official_chat_announcement"] = 1
    if same_src:
        for f in ("time", "price", "reg_info", "date", "date_end"):
            if ev.get(f) and existing.get(f) and ev[f] != existing[f]:
                patch[f] = ev[f]
        default_place = venues.place_with_fixed_address(ev.get("source"), None)
        if (default_place and ev.get("date") and ev.get("date") == existing.get("date")
                and ev.get("source_url") and venues.confirms_place(ev.get("raw_text"), ev.get("place"))):
            old_place = existing.get("place")
            if (not venues.confirms_place(existing.get("raw_text"), old_place)
                    and venues.place_with_fixed_address(ev.get("source"), old_place) == default_place):
                patch.update(place=ev["place"], source_url=ev["source_url"], raw_text=ev["raw_text"],
                             qa_checked=0)
                if ev["place"] != old_place:
                    patch.update(lat=None, lon=None)
    for f in ("time", "place", "venue_link", "price", "source_url", "date"):
        if not existing.get(f) and ev.get(f):
            patch[f] = ev[f]
    # Admission terms belong to one announcement. A fuzzy match across sources
    # must not attach another organizer's booking link or closing date.
    if same_src and ev.get("source_url") == existing.get("source_url"):
        for f in ("url", "reg_info", "reg_contact", "date_end"):
            if not existing.get(f) and ev.get(f):
                patch[f] = ev[f]
    # category defaults to "другое" (never empty, see normalizer._to_dict) so
    # the emptiness check above can never replace it — needs its own rule to
    # let a fuller duplicate upgrade a generic first guess.
    if existing.get("category") == "другое" and ev.get("category") not in (None, "другое"):
        patch["category"] = ev["category"]
    # a fuller factual summary
    if len(ev.get("summary") or "") > len(existing.get("summary") or ""):
        patch["summary"] = ev["summary"]
    if patch:
        db.update_event(existing["id"], **patch)


_RECURRING_MEETING_RE = re.compile(
    r"\b(?:регулярн\w*|еженедельн\w*|ежемесячн\w*|каждую\s+(?:неделю|среду|пятницу|субботу)|"
    r"каждый\s+(?:месяц|понедельник|вторник|четверг)|каждое\s+воскресенье|"
    r"(?:weekly|monthly)\b|every\s+(?:week|month|monday|tuesday|wednesday|thursday|friday|saturday|sunday))\b",
    re.IGNORECASE,
)


async def official_chat_announcement(client, chat, message) -> bool:
    if chat is None or getattr(chat, "broadcast", False):
        return False
    raw = message.message or ""
    if not _RECURRING_MEETING_RE.search(raw) or scheduling.is_personal_gathering({"raw_text": raw}):
        return False
    sender_id = message.sender_id
    if sender_id is None:
        return False
    if sender_id == utils.get_peer_id(chat):
        return True  # posted as the group itself
    try:
        if sender_id > 0:
            return (await client.get_permissions(chat, sender_id)).is_creator
        from telethon.tl.functions.channels import GetFullChannelRequest
        full = await client(GetFullChannelRequest(channel=chat))
        linked_id = getattr(full.full_chat, "linked_chat_id", None)
        return bool(linked_id and sender_id == utils.get_peer_id(PeerChannel(linked_id)))
    except (errors.RPCError, ValueError, TypeError):
        return False


def build(pending_queue: asyncio.Queue) -> TelegramClient:
    # catch_up=True: posts that appeared while the bot was down or restarting are
    # fetched on reconnect instead of being lost (Telethon replays missed updates)
    client = TelegramClient("kld_reader_session", API_ID, API_HASH,
                            proxy=telethon_proxy(), catch_up=True)
    valid_ids: set[int] = set()
    member: set[int] = set()   # chats the account is in (updated as we auto-join)
    # pid -> allowed forum-topic ids, for sources scoped to one topic of a
    # multi-topic chat (e.g. one relevant thread inside a big services chat).
    # A pid absent here has no topic restriction (every message counts).
    topic_restrict: dict[int, set[int]] = {}

    deferred_sources = deque()
    resume_resolution_at = 0.0

    def _remember_source(pid: int, topic: int | None) -> None:
        valid_ids.add(pid)
        if topic is not None:
            topic_restrict.setdefault(pid, set()).add(topic)

    async def _resolve_sources():
        """Warm the entity cache from current dialogs before resolving handles."""
        nonlocal resume_resolution_at
        loop = asyncio.get_running_loop()
        sources = list(load_sources())
        try:
            async for d in client.iter_dialogs():
                member.add(utils.get_peer_id(d.entity))
                if d.is_group or d.is_channel:
                    label = getattr(d.entity, "username", None) or d.entity.title
                    db.set_telegram_source_kind(label, broadcast=bool(getattr(d.entity, "broadcast", False)))
        except Exception as exc:
            print(f"[reader] не удалось дочитать список диалогов: {type(exc).__name__}")

        joined, stop_join = 0, False
        for index, source in enumerate(sources):
            chat, topic = source_chat(source), source_topic(source)
            try:
                pid = utils.get_peer_id(await client.get_input_entity(chat))
            except errors.FloodWaitError as exc:
                deferred_sources.extend(sources[index:])
                resume_resolution_at = loop.time() + max(1, exc.seconds)
                print(f"[reader] отложено источников: {len(deferred_sources)}, пауза Telegram {exc.seconds} с")
                break
            except Exception as exc:
                print(f"[reader] источник пропущен ({source_label(source)}): {type(exc).__name__}")
                continue
            _remember_source(pid, topic)
            if AUTO_JOIN and pid not in member and not stop_join and joined < AUTO_JOIN_CAP:
                try:
                    await client(JoinChannelRequest(chat))
                    joined += 1
                    member.add(pid)
                    await asyncio.sleep(5)
                except errors.FloodWaitError as exc:
                    print(f"[reader] join FloodWait {exc.seconds}s — авто-подписка до след. цикла")
                    stop_join = True
                except Exception as exc:
                    print(f"[reader] не смог вступить {chat}: {type(exc).__name__}")
            await asyncio.sleep(0.3)
        print(f"[reader] распознано чатов: {len(valid_ids)}/{len(sources)}; "
              f"в диалогах: {len(valid_ids & member)}; вступил в {joined} новых")

    async def _retry_sources():
        loop = asyncio.get_running_loop()
        while deferred_sources:
            await asyncio.sleep(max(0, resume_resolution_at - loop.time()))
            added = 0
            for _ in range(min(12, len(deferred_sources))):
                source = deferred_sources[0]
                try:
                    pid = utils.get_peer_id(await client.get_input_entity(source_chat(source)))
                except errors.FloodWaitError as exc:
                    print(f"[reader] повторная проверка приостановлена Telegram на {exc.seconds} с")
                    await asyncio.sleep(max(1, exc.seconds))
                    break
                except Exception as exc:
                    print(f"[reader] источник пропущен ({source_label(source)}): {type(exc).__name__}")
                else:
                    _remember_source(pid, source_topic(source))
                    added += 1
                deferred_sources.popleft()
                await asyncio.sleep(1)
            if added or not deferred_sources:
                print(f"[reader] доразобрал источников: {added}; "
                      f"в диалогах: {len(valid_ids & member)}; осталось: {len(deferred_sources)}")
            if deferred_sources:
                await asyncio.sleep(60)

    client._resolve_sources = _resolve_sources

    async def _join_worker():
        """Gently work through the backlog of not-yet-joined sources so they stop
        being silent — a few every half hour, stopping on FloodWait, until done."""
        await _retry_sources()
        while AUTO_JOIN:
            await asyncio.sleep(1800)  # 30 min
            did = 0
            for s in load_sources():
                if did >= 5:
                    break
                chat, topic = source_chat(s), source_topic(s)
                try:
                    pid = utils.get_peer_id(await client.get_input_entity(chat))
                    if pid in member:
                        continue
                    await client(JoinChannelRequest(chat))
                    member.add(pid)
                    valid_ids.add(pid)
                    if topic is not None:
                        topic_restrict.setdefault(pid, set()).add(topic)
                    did += 1
                    await asyncio.sleep(5)
                except errors.FloodWaitError as fw:
                    print(f"[reader] join FloodWait {fw.seconds}s — пауза до след. цикла")
                    break
                except Exception:
                    continue
            if did:
                print(f"[reader] фоновая авто-подписка: +{did} новых источников")

    client._join_worker = _join_worker

    async def _views_worker():
        """Periodically refresh view/forward counts for recently-posted events
        — real audience engagement (vs. just your approve/reject decisions),
        for eventually informing taste scoring and seeing what resonates."""
        while True:
            await asyncio.sleep(3600)  # hourly
            rows = db.posted_recent(14)
            if not rows:
                continue
            ids = [r["post_msg_id"] for r in rows]
            try:
                msgs = await client.get_messages(PUBLISH_CHANNEL, ids=ids)
            except Exception as e:
                print(f"[reader] views refresh failed: {e}")
                continue
            by_id = {m.id: m for m in (msgs or []) if m}
            updated = 0
            for r in rows:
                m = by_id.get(r["post_msg_id"])
                if not m:
                    continue
                views, fwds = getattr(m, "views", None), getattr(m, "forwards", None)
                if views != r.get("views") or fwds != r.get("forwards"):
                    db.set_stats(r["id"], views, fwds)
                    updated += 1
            if updated:
                print(f"[reader] обновил просмотры/репосты у {updated} постов")

    client._views_worker = _views_worker

    @client.on(events.NewMessage())
    async def on_new_post(event):
        if event.chat_id not in valid_ids:
            return  # not one of our sources
        db.set_meta("last_reader_msg_at", datetime.now(timezone.utc).isoformat())  # liveness, see heartbeat_worker
        allowed_topics = topic_restrict.get(event.chat_id)
        if allowed_topics is not None:
            rt = event.message.reply_to
            topic_id = (rt.reply_to_top_id or rt.reply_to_msg_id) if (rt and rt.forum_topic) else None
            if topic_id not in allowed_topics:
                return  # this chat is scoped to specific topic(s); not one of them
        text = event.message.message
        if not text or len(text) < 15:
            return  # skip stickers, one-word posts, etc.
        if not _looks_like_event(text):
            return  # cheap gate before spending an LLM call (matters for chats)

        # a stable, human-readable source label for the moderation card
        chat = await event.get_chat()
        uname = getattr(chat, "username", None)
        source = uname or getattr(chat, "title", str(event.chat_id))
        if chat is not None:
            db.set_telegram_source_kind(source, broadcast=bool(getattr(chat, "broadcast", False)))
        from config import is_blocked_source
        if is_blocked_source(source) or is_blocked_source(getattr(chat, "title", "")):
            return  # banned source: skip before any LLM call
        official = await official_chat_announcement(client, chat, event.message)
        # lazily fetch channel description (bio) for LLM context
        global _bio_cache
        if '_bio_cache' not in globals():
            _bio_cache = {}
            
        bio = _bio_cache.get(event.chat_id)
        if bio is None:
            try:
                from telethon.tl.functions.channels import GetFullChannelRequest
                full = await event.client(GetFullChannelRequest(channel=chat))
                bio = full.full_chat.about or ""
            except Exception as e:
                print(f"[reader] failed to fetch bio for {source}: {e}")
                bio = ""
            _bio_cache[event.chat_id] = bio

        # link to the original announcement post
        if uname:
            source_url = f"https://t.me/{uname}/{event.message.id}"
        else:  # private channel/chat -> t.me/c/<internal id>/<msg id>
            internal = str(event.chat_id).replace("-100", "", 1).lstrip("-")
            source_url = f"https://t.me/c/{internal}/{event.message.id}"

        try:
            post_date = event.message.date.astimezone(timezone(timedelta(hours=TZ_OFFSET_HOURS))).date()
        except Exception:
            post_date = datetime.now(timezone(timedelta(hours=TZ_OFFSET_HOURS))).date()

        media_path = None
        if event.message.photo or event.message.video:
            try:
                MEDIA_DIR.mkdir(exist_ok=True)
                media_path = await event.message.download_media(file=str(MEDIA_DIR))
            except Exception as e:
                print(f"[reader] media download failed: {e}")

        # An aggregator digest often lists several unrelated events as just a
        # title+date line, with the real details (time, venue, price, how to
        # register) living in a linked telegra.ph article — pull those instead
        # of normalizing the thin digest text, or the LLM has nothing to work
        # with (this was silently producing place=None/time=None for every
        # kenigevents-style digest post before this fix).
        tg_urls = telegraph.extract_urls(text, event.message.entities)
        blobs = []  # (text_for_llm, source_url_for_this_blob)
        if tg_urls:
            for url in tg_urls[:MAX_TG_LINKS]:
                art = await telegraph.fetch_text(url)
                if art:
                    blobs.append((art, url))
            if not blobs:
                return  # every article fetch failed — nothing to work with
        else:
            blobs = [(_text_with_entity_links(text, event.message.entities), source_url)]

        all_events = []  # (ev, source_url_for_this_blob)
        for blob_text, blob_source_url in blobs:
            try:
                blob_events = await normalize_all_chunked(blob_text, source, post_date, source_bio=bio)
            except llm.LLMUnavailable:
                db.deadletter_add(blob_text, source, blob_source_url, post_date.isoformat(), media_path,
                                  official_chat_announcement=official)
                print(f"[reader] LLM недоступен → dead-letter ({source})")
                continue
            except Exception as e:
                print(f"[reader] normalize error from {source}: {e}")
                continue
            for ev in blob_events:
                all_events.append((ev, blob_source_url))

        if not all_events:
            return  # not an event (or none found)

        apply_admission(event.message, all_events, source_url)
        # A roundup image belongs to the whole programme, not its first entry.
        for i, (ev, blob_source_url) in enumerate(all_events):
            # a cancellation notice: withdraw the matching queued event instead of
            # creating a new one (an already-posted event is left for the moderator)
            if _CANCEL_RE.search(ev.get("raw_text") or ""):
                gone = _find_duplicate(ev)
                if gone and gone.get("status") != "posted":
                    db.set_status(gone["id"], "rejected")
                    print(f"[reader] отмена → снял #{gone['id']}: {gone.get('title')!r}")
                else:
                    print(f"[reader] отмена, совпадения в очереди нет: {ev.get('title')!r}")
                continue
            reason = intake_skip_reason(ev)
            if reason:
                print(f"[reader] {reason}: {ev.get('title')!r} ({source})")
                continue
            # for a digest post this is the event's own telegra.ph article: the real
            # page with details, one hop closer to the source than the digest post
            ev["source_url"] = blob_source_url
            ev["official_chat_announcement"] = official
            ev["media_path"] = feed_media(media_path, ev.get("raw_text")) if len(all_events) == 1 and blob_source_url == source_url else None
            # digest sources (kenigevents et al.) often attach nothing to the
            # Telegram message itself — the real photo lives in the linked
            # telegra.ph article (same place its text came from, above)
            if not ev["media_path"] and blob_source_url and "telegra.ph/" in blob_source_url:
                ev["media_path"] = await telegraph.download_image(blob_source_url, MEDIA_DIR)

            # same event from another source? merge the new details into the existing
            # card instead of dropping (fuller post, best photo) — smarter than dedup
            dupe = _find_duplicate(ev)
            if dupe:
                if dupe.get("status") != "posted" and not feed_media(dupe.get("media_path")) and ev["media_path"]:
                    db.update_event(dupe["id"], media_path=ev["media_path"])
                _merge_into(dupe, ev)
                print(f"[reader] дубль → обогатил #{dupe['id']}: {ev['title']!r}")
                continue

            # compose() (the expensive Opus call that writes the actual post
            # text) is deliberately NOT called here anymore — it used to run
            # for every candidate that reached this point, but with posting
            # throttled to a handful/day (2026-08-29 strategy review) most
            # composed candidates were never published at all. Deferred to
            # moderator.publish(), which composes on demand only for the
            # event actually being sent — normalizer's cheap title/summary
            # (already set above) is enough for the moderation card and the
            # afisha board in the meantime (render.fmt falls back to them).

            # AUTOPILOT: a dated, non-grand, complete event goes straight onto the
            # schedule at its optimal slot (within LEAD_DAYS of the event,
            # category-appropriate time of day) — but only once taste_score has
            # enough decisions (>=15) to mean anything AND clears AUTOPILOT_MIN;
            # before that (cold start) or below threshold, it waits for a manual
            # ✅ instead. It still lands as a card either way so you can 🗑 an
            # auto-slotted one before it fires.
            score = taste.taste_score(ev["source"], ev["category"], ev.get("is_grand"))
            low_taste = taste.enough_data() and score < AUTOPILOT_MIN
            # Holds SLOT_LOCK from the slot decision through the insert commit —
            # optimal_slot() only reads DB state at call time, so another
            # background worker (dead-letter recovery, the catch-up re-slotter)
            # computing a slot concurrently could otherwise pick the same
            # "free" one before either had written it (real incident 2026-09-07).
            async with scheduling.SLOT_LOCK:
                if (ev.get("is_grand") or not ev.get("date") or not scheduling.has_details(ev) or low_taste
                        or config.is_solo_banned(ev) or db.board_only_source(ev)):
                    ev["post_at"] = None
                else:
                    slot = scheduling.optimal_slot(ev, urgent=ev.get("limited_slots"))
                    if slot is None:
                        # no POST_MIN_INTERVAL_MIN-respecting slot before the event
                        # starts — leave post_at unset (manual-attention bucket)
                        # rather than force a colliding slot.
                        ev["post_at"] = None
                    else:
                        slot_local_day = (slot + timedelta(hours=TZ_OFFSET_HOURS)).date().isoformat()
                        capped = False
                        for name, matcher, cap in _TOPIC_CAPS:
                            if (matcher(ev)
                                    and _topic_publish_day_count(matcher, slot_local_day) >= cap):
                                print(f"[reader] лимит «{name}» {cap}/день публикаций на {slot_local_day} "
                                      f"достигнут, пропускаю: {ev.get('title')!r}")
                                capped = True
                                break
                        if capped:
                            continue
                        ev["post_at"] = slot.isoformat()

                # re-check right before the write, inside the lock — closes the
                # race where a concurrent handler for the SAME event (posted to
                # another source at nearly the same instant) passed the first
                # check too, while this one was busy composing.
                async with _insert_lock:
                    dupe2 = _find_duplicate(ev)
                    if dupe2:
                        if dupe2.get("status") != "posted" and not feed_media(dupe2.get("media_path")) and ev["media_path"]:
                            db.update_event(dupe2["id"], media_path=ev["media_path"])
                        _merge_into(dupe2, ev)
                        print(f"[reader] дубль (поздняя проверка) → обогатил #{dupe2['id']}: {ev['title']!r}")
                        continue
                    row_id = db.insert_pending(ev)
            if row_id > 0:
                mode = "авто" if ev["post_at"] else "ручное"
                print(f"[reader] pending #{row_id} [{mode}, вкус {score:.2f}]: {ev['title']!r} ({source})")
                await pending_queue.put(row_id)

    return client
