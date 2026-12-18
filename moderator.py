"""
The WRITER: a normal @BotFather bot. Everything public happens here.

  1. Moderation cards — each parsed event (photo + human copy) with
     Post now / Edit / Skip / Snooze buttons and the auto-publish time.
  2. Scheduler — publishes due events, ≤1 per interval, outside quiet hours;
     plus a weekly snapshot digest with a push.
  3. Live weekly board — one pinned message the bot keeps editing.
  4. Commands — /week, /pending, /help.

Formatting lives in render.py (pure, no Telegram) so it can be previewed offline.
Reader (user account) only reads; the bot does all posting/editing/pinning.
"""

import asyncio
import hashlib
import html
import os
import re
from datetime import datetime, timedelta, timezone

from telethon import TelegramClient, Button, errors, events, utils
from telethon.errors import MessageNotModifiedError

import db
import editorial
import channel_metrics
import channel_features
import growth
import llm
import taste
import ranking
import render
import scheduling
import config
import community
import assistant
from config import (
    API_ID, API_HASH, PUBLISH_CHANNEL, MOD_CHAT,
    SCHEDULER_TICK_SEC, DIGEST_REFRESH_MIN,
    POST_MIN_INTERVAL_MIN, DAILY_CAP, RANK_PULL, RANK_MIN, QUIET_START_HOUR, QUIET_END_HOUR,
    TZ_OFFSET_HOURS, telethon_proxy,
    DISCUSSION_CHAT, CHANNEL_URL, HORIZON_DAYS, AUTO_REJECT_GRAND,
    CLEANUP_GRACE_DAYS, DAILY_BOARD_HOUR, EVENING_PREVIEW_HOUR, URGENT_WINDOW_HOURS,
    QA_INTERVAL_HOURS, QA_POSTED_LOOKBACK_HOURS, QA_ENABLED, SEED_COMMENT_ENABLED,
    AUTO_COVERS, WEEKEND_TOP_ENABLED, FREE_ROUNDUP_ENABLED,
)

# Local UTC offset (per-city) — quiet hours, auto-post times, weekly schedule.
KLD_OFFSET = timedelta(hours=TZ_OFFSET_HOURS)

# who is currently editing which event (sender_id -> event_id)
_pending_edits: dict[int, int] = {}
# who is currently typing a custom schedule time (sender_id -> event_id)
_pending_sched: dict[int, int] = {}
# AI-assistant intents awaiting Да/Отмена (sender_id -> Intent)
_pending_intents: dict[int, "assistant.Intent"] = {}
# proofread fixes proposed by preview, awaiting apply (event_id -> (headline, body))
_pending_fixes: dict[int, tuple[str, str]] = {}
# schedule plans proposed by recommend_schedule, awaiting apply (sender_id -> list of SlotProposal)
_pending_plans: dict[int, list] = {}
# users who explicitly pressed "➕ Предложить событие" in PM
_pending_ugc: set[int] = set()
# moderator who pressed "✨ Подобрать" in /menu to test/use the public AI concierge
_pending_search: set[int] = set()

_PRESET_HOURS = {"t18": (0, 18), "m10": (1, 10), "m12": (1, 12), "m18": (1, 18)}


def _sched_time(token: str) -> datetime | None:
    """Preset token -> UTC publish datetime."""
    now = datetime.now(timezone.utc)
    local = now + KLD_OFFSET
    if token.startswith("+"):
        try:
            return now + timedelta(minutes=int(token[1:]))
        except ValueError:
            return None
    if token in _PRESET_HOURS:
        days, hh = _PRESET_HOURS[token]
        tl = (local + timedelta(days=days)).replace(hour=hh, minute=0, second=0, microsecond=0)
        if tl <= local:
            tl += timedelta(days=1)
        return tl - KLD_OFFSET
    return None


# Month name -> number, matched by stem so "июля"/"июль"/"июн" all resolve.
_MONTH_STEMS = (
    ("янв", 1), ("фев", 2), ("мар", 3), ("апр", 4), ("июн", 6), ("июл", 7),
    ("авг", 8), ("сен", 9), ("окт", 10), ("ноя", 11), ("дек", 12), ("ма", 5),
)  # "ма" last so "мар"/"май"/"мая" are tried against "мар" first


def _month_num(word: str) -> int | None:
    for stem, n in _MONTH_STEMS:
        if word.startswith(stem):
            return n
    return None


def _daypart_hour(h: int, part: str) -> int:
    """1–12 hour + Russian daypart word -> 24h hour."""
    if part == "утра":
        return 0 if h == 12 else h            # 12 утра=0, 5–11 утра как есть
    if part == "дня":
        return h + 12 if 1 <= h <= 5 else h   # 12 дня=12, 1–5 дня=13–17
    if part == "вечера":
        return h + 12 if h < 12 else h        # 5–11 вечера=17–23
    if part == "ночи":
        return 0 if h == 12 else h            # 12 ночи=0, 1–4 ночи=1–4
    return h


def _parse_when(s: str) -> datetime | None:
    """Free-typed time -> UTC datetime. Понимает:
    '18:00', '12.07 18:00', 'завтра 15:00', '10 утра', '6 вечера',
    'завтра 10 утра', '8 июля 18:00', '8 июля 10 утра'."""
    s = " ".join(s.strip().lower().replace(" в ", " ").split())
    now = datetime.now(timezone.utc)
    local = now + KLD_OFFSET
    tl = None
    _part = r"(?:[:.](\d{2})|\s*(утра|дня|вечера|ночи))"  # ':MM' OR a daypart word

    def _hm(hh_str, mm_str, part):
        hh = int(hh_str)
        mm = int(mm_str) if mm_str else 0
        if part:
            hh = _daypart_hour(hh, part)
        return (hh, mm) if 0 <= hh <= 23 and 0 <= mm <= 59 else (None, None)

    # 1) DD.MM HH:MM
    m = re.match(r"^(\d{1,2})[.\-/](\d{1,2})\s+(\d{1,2}):(\d{2})$", s)
    if m:
        d, mo, hh, mm = map(int, m.groups())
        try:
            tl = local.replace(month=mo, day=d, hour=hh, minute=mm, second=0, microsecond=0)
            if tl < local:  # date already passed this year -> next year
                tl = tl.replace(year=tl.year + 1)
        except ValueError:
            return None

    # 2) "8 июля 18:00" / "8 июля 10 утра"
    if tl is None:
        m = re.match(r"^(\d{1,2})\s+([а-яё]+)\s+(\d{1,2})" + _part + r"$", s)
        if m:
            mo = _month_num(m.group(2))
            hh, mm = _hm(m.group(3), m.group(4), m.group(5))
            if mo and hh is not None:
                try:
                    tl = local.replace(month=mo, day=int(m.group(1)),
                                       hour=hh, minute=mm, second=0, microsecond=0)
                    if tl < local:
                        tl = tl.replace(year=tl.year + 1)
                except ValueError:
                    return None

    # 3) "сегодня/завтра/послезавтра 15:00" / "... 10 утра"
    if tl is None:
        m = re.match(r"^(сегодня|завтра|послезавтра)\s+(\d{1,2})" + _part + r"$", s)
        if m:
            add = {"сегодня": 0, "завтра": 1, "послезавтра": 2}[m.group(1)]
            hh, mm = _hm(m.group(2), m.group(3), m.group(4))
            if hh is not None:
                tl = (local + timedelta(days=add)).replace(
                    hour=hh, minute=mm, second=0, microsecond=0)

    # 4) bare "18:00"
    if tl is None:
        m = re.match(r"^(\d{1,2}):(\d{2})$", s)
        if m:
            hh, mm = _hm(m.group(1), m.group(2), None)
            if hh is not None:
                tl = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if tl <= local:
                    tl += timedelta(days=1)

    # 5) bare "10 утра" / "6 вечера"
    if tl is None:
        m = re.match(r"^(\d{1,2})\s*(утра|дня|вечера|ночи)$", s)
        if m:
            hh, _ = _hm(m.group(1), None, m.group(2))
            if hh is not None:
                tl = local.replace(hour=hh, minute=0, second=0, microsecond=0)
                if tl <= local:
                    tl += timedelta(days=1)

    return (tl - KLD_OFFSET) if tl else None


def _clamp_post_at(ev: dict, proposed_utc: datetime) -> datetime:
    """Ensure post_at is not strictly after the event starts."""
    if not ev.get("date"):
        return proposed_utc
    try:
        dt_str = ev["date"]
        time_str = ev.get("time") or "23:59"
        time_str = time_str.split("-")[0].split("—")[0].strip()
        if ":" not in time_str:
            time_str = "23:59"
        local_event_dt = datetime.strptime(f"{dt_str} {time_str}", "%Y-%m-%d %H:%M")
        event_utc = local_event_dt.replace(tzinfo=timezone.utc) - KLD_OFFSET
        if proposed_utc >= event_utc:
            now = datetime.now(timezone.utc)
            clamped = event_utc - timedelta(hours=4)
            if clamped < now:
                clamped = now + timedelta(minutes=2)
            if event_utc < now:
                return now + timedelta(minutes=2)
            return clamped
    except Exception as e:
        print(f"[_clamp_post_at] error parsing event date/time: {e}")
    return proposed_utc


async def _seed_comment(post: str) -> str:
    """Only the visible, final Telegram copy can inform the first comment."""
    if not SEED_COMMENT_ENABLED:
        return ""
    import composer
    try:
        return await composer.seed_comment(html.unescape(_HTML_TAG_RE.sub("", post)), db.seed_recent())
    except Exception as exc:
        print("[seed] skipped", type(exc).__name__)
        return ""


def _local(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        return (datetime.fromisoformat(iso) + KLD_OFFSET).strftime("%d.%m %H:%M")
    except Exception:
        return "—"


def _chunks(text: str, limit: int = 4000) -> list[str]:
    """Split a long reply into Telegram-sized pieces (<4096) on line breaks so a
    big schedule doesn't trip MessageTooLongError. A single over-long line is hard
    -split as a last resort."""
    out: list[str] = []
    buf = ""
    for line in text.split("\n"):
        while len(line) > limit:  # pathological single line
            out.append(line[:limit])
            line = line[limit:]
        add = line if not buf else buf + "\n" + line
        if len(add) > limit:
            out.append(buf)
            buf = line
        else:
            buf = add
    if buf:
        out.append(buf)
    return out or [""]


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_ENTITY_RE = re.compile(r"<(?:a|b|strong|i|em|u|s|del|code|pre|blockquote|tg-spoiler|tg-emoji)(?=[\s>])", re.I)


def _visible_len(s: str) -> int:
    """Telegram's ~4096 cap applies to the text AFTER HTML entity parsing —
    i.e. the plain rendered text, not the raw '<a href="...">' markup (real
    incident/misunderstanding: a board that measured 8404 raw chars actually
    displays as only 4084 visible ones — comfortably one message — because
    every link's tag overhead never counts against the limit at all)."""
    return len(html.unescape(_HTML_TAG_RE.sub("", s)))


def _chunks_html(text: str, limit: int = 4096, entity_limit: int = 90) -> list[str]:
    """Like _chunks(), but sizes against the VISIBLE text length (see
    _visible_len) instead of the raw markup length — for HTML-formatted
    content (e.g. daily_board_text's per-event <a href> links) where the two
    diverge by roughly 2x and using raw length would split messages that
    actually fit fine as one. Also leave room below Telegram’s 100-entity
    limit so links are not silently discarded."""
    out: list[str] = []
    buf = ""
    for line in text.split("\n"):
        while _visible_len(line) > limit:  # pathological single line
            # can't safely hard-cut mid-tag; fall back to raw-length slicing
            # for this one line only — better a slightly-off split than a
            # broken <a> tag.
            out.append(line[:limit])
            line = line[limit:]
        add = line if not buf else buf + "\n" + line
        if _visible_len(add) > limit or len(_HTML_ENTITY_RE.findall(add)) > entity_limit:
            out.append(buf)
            buf = line
        else:
            buf = add
    if buf:
        out.append(buf)
    return out or [""]


def _single_day_message(rows, day):
    """Keep the live channel board in one post. Private boards remain complete."""
    rows = render.board_safe(rows)
    def fits(text):
        visible = html.unescape(_HTML_TAG_RE.sub("",text))
        return len(visible.encode("utf-16-le")) <= 8180 and len(_HTML_ENTITY_RE.findall(text)) <= 90

    original = render.daily_board_text(rows, day)
    if fits(original):
        return original
    def compact(events, limit):
        items = []
        for e in events:
            label = render.short_title(e)
            if len(label)>limit:
                label = label[:limit-1].rsplit(" ",1)[0].rstrip(" ,—") + "…"
            items.append(dict(e, headline=label))
        return render.daily_board_text(items,day).replace("<i>", "").replace("</i>", "")

    for limit in (140,90,75,60,48,38):
        text = compact(rows,limit)
        if fits(text):
            return text
    username = db.get_meta("public_bot_username")
    link = (f'<a href="https://t.me/{username}?start=day_{day.replace("-", "")}">Все события дня ({len(rows)}) →</a>'
            if username else "Полная программа в боте · /today")
    for n in range(min(82,len(rows)-1),0,-5):
        text = compact(editorial.picks(rows,n,balance_hours=True),48)+"\n\n"+link
        if fits(text):
            return text
    return "Афиша · "+render.human_date(day)+"\n"+link


def _single_week_message(chunks: list[str]) -> str:
    for per_day in range(8, 0, -1):
        compact = _chunks_html(render.digest_text(title_limit=82, per_day_limit=per_day), limit=4090)
        if len(compact) == 1:
            return compact[0]
    return chunks[0]


_PUBLISH_QA_FIELDS = ("headline", "body", "title", "summary", "category", "source", "source_url", "raw_text",
                      "date", "date_end", "time", "place", "price", "reg_info", "reg_contact", "reg_deadline", "url", "venue_link")
PUBLISH_QA_ENABLED = os.environ.get("PUBLISH_QA_ENABLED", "1").lower() not in ("0", "false", "")


def _publication_timing(ev: dict) -> str:
    if ev.get("status") == "posted":
        return "Уже опубликовано"
    if ev.get("status") in ("rejected", "archived"):
        return "Снято с публикации"
    if db.board_only_source(ev) or config.is_solo_banned(ev):
        return "Только в афише"
    if ev.get("status") == "scheduled" and ev.get("post_at"):
        return f"Назначено вручную на {_local(ev['post_at'])}. Отправка может задержаться."
    if ev.get("status") == "pending" and ev.get("date") and not ev.get("is_grand") and scheduling.has_details(ev):
        return "Кандидат на автопубликацию"
    return "Время публикации не назначено"


def _recurring_entry_needs_venue_evidence(ev: dict) -> bool:
    raw = ev.get("raw_text") or ""
    parts = re.split(r"^\s*регулярные (?:встречи|события|мероприятия)\s*$", raw, flags=re.I | re.M)
    if len(parts) == 1:
        return False
    titles = [ev.get(key) or "" for key in ("title", "headline")]
    normalize = lambda value: " ".join(re.findall(r"\w+", value.casefold()))
    for item in parts[1].strip().split("\n\n"):
        lines = item.splitlines()
        if not lines or not any(re.match(r"^\s*регулярно\s*:", line, re.I) for line in lines[1:]):
            continue
        label = normalize(lines[0])
        if label and any(f" {label} " in f" {normalize(title)} " for title in titles):
            place = normalize(ev.get("place") or "")
            return not place or f" {place} " not in f" {normalize(' '.join(lines[1:]))} "
    return False


async def _check_publish_copy(ev: dict, *, automatic=True) -> tuple[dict, str | None]:
    import composer

    candidate = dict(ev)
    if scheduling.listing_lacks_description(candidate):
        return candidate, "В исходной подборке у события только название и условия входа. Нужен отдельный анонс с описанием."
    if _recurring_entry_needs_venue_evidence(candidate):
        return candidate, ("У этой позиции в афише нет подтверждения указанной площадки. "
                           "Сверьте место по отдельному анонсу организатора.")
    if scheduling.price_reg_info_contradicts(candidate):
        candidate["reg_info"] = None
    if not PUBLISH_QA_ENABLED:
        return candidate, None

    async def verify():
        facts = composer.facts_for(candidate) + (
            f"\nИсточник: {candidate.get('source')}\nВремя: {candidate.get('time') or '—'}"
            f"\nДата окончания: {candidate.get('date_end') or '—'}"
            f"\nЦена: {candidate.get('price') or '—'}\nУсловия входа: {candidate.get('reg_info') or '—'}"
            f"\nЗапись: {candidate.get('reg_contact') or '—'}"
        )
        return await composer.verify(candidate.get("headline") or candidate["title"], candidate["body"], facts,
                                     place=candidate.get("place"), date=candidate.get("date"))

    verdict = await verify()
    if verdict is None:
        return candidate, "Проверка временно недоступна. Бот повторит попытку."
    def weak(v):
        return automatic and v.ok and getattr(v, "appeal", None) in (1, 2, 3)

    if weak(verdict) or (not verdict.ok and verdict.category in {"language", "script", "nonsense_word", "fabrication"}):
        headline, body = await composer.compose(candidate, strict=True)
        if headline and body:
            candidate.update(headline=render.clean_text(headline), body=render.clean_text(body))
            verdict = await verify()
            if verdict is None:
                return candidate, "Повторная проверка исправленного текста временно недоступна."
    if weak(verdict):
        return candidate, "Слабый анонс после перепроверки. " + (verdict.reason or "Нужны подробности программы.")
    return candidate, None if verdict.ok else (verdict.issue or "Сверьте текст и данные с анонсом.")


def build(pending_queue: asyncio.Queue, reader_client: TelegramClient | None = None) -> TelegramClient:
    bot = TelegramClient("kld_bot_session", API_ID, API_HASH,
                         proxy=telethon_proxy())
    bot.parse_mode = "html"

    # ---- shared actions ----------------------------------------------------

    async def publish(ev: dict, *, automatic: bool = True) -> bool:
        # NB: no inline buttons on channel posts — an inline keyboard suppresses
        # Telegram's native "Comments" button, and we want comments (the linked
        # discussion group) as the engagement surface. Coordination link lives in
        # the post footer instead.
        sent = False      # True once the post is really in the channel
        claimed = False   # True while the event is held in status 'posting'
        prev_status = ev.get("status") or "pending"
        try:
            if db.board_only_source(ev) or (automatic and not await _autopost_ready(ev)):
                return False
            # a failed compose is retried at most every 10 minutes, not every tick
            _cf = db.get_meta(f"compose_fail:{ev['id']}")
            if _cf:
                try:
                    if datetime.now(timezone.utc) - datetime.fromisoformat(_cf) < timedelta(minutes=10):
                        return False
                except ValueError:
                    pass
            # compose() is deferred here from reader.py's intake (2026-08-29) —
            # only the small number of events actually reaching publish() pay
            # for the expensive Opus call now, not every candidate that passed
            # the cheap normalizer. Skip if already composed (an operator's
            # "✏️ Править" edit already set headline/body directly — never
            # overwrite that with a fresh compose).
            fresh_copy = not ev.get("body")
            if fresh_copy:
                from composer import compose
                _h0, _b0 = await compose(ev, strict=True)
                if not _h0 or not _b0:
                    # the LLM is down or gave nothing usable: keep the event queued
                    # rather than publish the raw extraction text to the channel
                    db.set_meta(f"compose_fail:{ev['id']}", datetime.now(timezone.utc).isoformat())
                    print(f"[publish] compose failed for #{ev['id']}, held back (retry in 10 min)")
                    return False
                ev["headline"], ev["body"] = _h0, _b0
                db.update_event(ev["id"], headline=ev["headline"], body=ev["body"])

            # mechanical text fixes (glued prepositions, double-escaped entities,
            # missing spaces) before rendering; anything a human should still look
            # at goes to the mod chat as one short note.
            _h, _b = render.clean_text(ev.get("headline")), render.clean_text(ev.get("body"))
            if (_h, _b) != (ev.get("headline"), ev.get("body")):
                ev["headline"], ev["body"] = _h, _b
                db.update_event(ev["id"], headline=_h, body=_b)
            qa_key = f"publish_qa_hold:{ev['id']}"
            snapshot = tuple(ev.get(key) for key in _PUBLISH_QA_FIELDS)
            fingerprint = hashlib.sha256(repr(snapshot).encode()).hexdigest()
            previous_hold = db.get_meta(qa_key)
            now = int(datetime.now(timezone.utc).timestamp())
            if automatic and previous_hold and previous_hold.startswith(fingerprint + ":") and PUBLISH_QA_ENABLED:
                retry_at = previous_hold.split(":", 1)[1]
                if retry_at == "review" or now - int(retry_at) < 600:
                    return False
            candidate, issue = await _check_publish_copy(ev, automatic=automatic)
            decision = None
            closing_line = ""
            if automatic and fresh_copy and PUBLISH_QA_ENABLED and not issue:
                import post_humor
                decision = await post_humor.suggest(candidate)
                if decision and not decision.control:
                    closing_line = decision.line
            current = db.get(ev["id"])
            if not current or tuple(current.get(key) for key in _PUBLISH_QA_FIELDS) != snapshot:
                return False
            if issue:
                print(f"[publish QA] held #{ev['id']}: {issue}")
                retry = str(now) if "временно недоступна" in issue else "review"
                if (not previous_hold or not previous_hold.startswith(fingerprint + ":")
                        or (retry == "review" and not previous_hold.endswith(":review"))):
                    await bot.send_message(MOD_CHAT, f"⚠️ Пост #{ev['id']} задержан до проверки.\n"
                                           f"{html.escape(issue[:500])}\n{html.escape(ev.get('source_url') or '')}",
                                           link_preview=False)
                db.set_meta(qa_key, f"{fingerprint}:{retry}")
                return False
            db.del_meta(qa_key)
            changes = {key: candidate.get(key) for key in ("headline", "body", "reg_info")
                       if candidate.get(key) != ev.get(key)}
            if changes:
                db.update_event(ev["id"], **changes)
                ev.update(changes)
            _issues = render.lint(ev)
            if _issues:
                print(f"[lint] #{ev['id']}: {'; '.join(_issues)}")
                try:
                    _lbl = html.escape((ev.get("headline") or ev.get("title") or "")[:60])
                    await bot.send_message(MOD_CHAT, f"⚠️ #{ev['id']} «{_lbl}»: "
                                                     + html.escape("; ".join(_issues)), link_preview=False)
                except Exception as _e:
                    print(f"[lint] note failed: {_e}")

            board_links = await _verified_event_board_links()
            post = render.fmt(ev, afisha_links=board_links)
            if closing_line:
                extended = ev["body"] + "\n\n" + closing_line
                variant = render.fmt({**ev, "body": extended}, afisha_links=board_links)
                if len(html.unescape(_HTML_TAG_RE.sub("", variant)).encode("utf-16-le")) <= 2048:
                    post = variant
                else:
                    closing_line = ""

            # Compute the seed comment BEFORE sending the post to avoid a race
            # condition where the discussion group auto-forward arrives while
            # we are awaiting the LLM generation.
            seed_text = None
            if SEED_COMMENT_ENABLED and DISCUSSION_CHAT:
                seed_text = await _seed_comment(post)
                
            import os as _os
            from reader import feed_media
            _mp = feed_media(ev.get("media_path"), ev.get("raw_text")) if automatic else ev.get("media_path")
            if _mp and not _os.path.exists(_mp):
                # a path written on another machine (e.g. a dev laptop) or a deleted
                # file must not wedge the publish loop: post without the photo
                print(f"[publish] media file missing for #{ev['id']}, posting without it: {_mp[:60]}")
                _mp = None
            # Auto-generate an editorial cover via Nano Banana / OpenAI when the
            # original post had no photo, so the channel feed stays visual.
            if not _mp and AUTO_COVERS:
                import covers
                if covers.configured():
                    try:
                        cover_path = covers.preview_path(ev["id"])
                        if not cover_path.is_file():
                            cover_path = await covers.generate(ev["id"], ev)
                        if cover_path.is_file():
                            _mp = str(cover_path)
                            db.attach_generated_cover(ev["id"], _mp)
                    except Exception as _ce:
                        print(f"[publish] auto-cover failed for #{ev['id']}: {type(_ce).__name__}")
            # take the event atomically BEFORE sending: a second attempt on the same
            # event (or a retry after a crash right after the send) cannot post twice
            current = db.get(ev["id"])
            if not current or any(current.get(key) != ev.get(key) for key in _PUBLISH_QA_FIELDS):
                return False
            if current.get("status") != prev_status or current.get("post_at") != ev.get("post_at"):
                return False  # the candidate was rescheduled while QA or cover generation ran
            now = datetime.now(timezone.utc)
            if scheduling.has_ended(current, now) or scheduling.reg_deadline_passed(current, now):
                return False
            if automatic and (not _can_post(now) or not await _autopost_ready(current)):
                return False
            if db.board_only_source(ev):
                return False
            if not db.claim_posting(ev["id"]):
                print(f"[publish] #{ev['id']} is already being published or posted, skipped")
                return False
            claimed = True
            if _mp and len(html.unescape(_HTML_TAG_RE.sub("", post)).encode("utf-16-le")) <= 2048:
                try:
                    msg = await bot.send_file(PUBLISH_CHANNEL, _mp, caption=post)
                except (errors.MediaCaptionTooLongError, errors.MediaInvalidError,
                        errors.PhotoInvalidDimensionsError, ValueError, OSError):
                    msg = await bot.send_message(PUBLISH_CHANNEL, post, link_preview=False)
            else:
                msg = await bot.send_message(PUBLISH_CHANNEL, post, link_preview=False)
            sent = True

            db.mark_published(ev["id"], msg.id, datetime.now(timezone.utc).isoformat())
            if decision and (decision.control or closing_line):
                post_humor.remember(ev, msg.id, decision)
            if closing_line:
                db.update_event(ev["id"], body=extended)
                ev["body"] = extended
            db.del_meta(f"compose_fail:{ev['id']}")
            if PUBLISH_QA_ENABLED:
                db.mark_qa_checked(ev["id"])
            # Set up RSVP tracking for this post — no button (see note above),
            # but the "+"-in-comments handler (community.py) needs a dvizh row
            # keyed by this channel_msg_id to resolve a reply back to this event.
            try:
                community.ensure_dvizh_for_event({**ev, "post_msg_id": msg.id})
            except Exception as e:
                print(f"[publish] dvizh setup failed for #{ev['id']}: {e}")
            # Always anchor the throttle to the REAL firing moment, never to
            # this post's own intended post_at slot. The previous version
            # anchored to post_at whenever it was "fresh" (within one
            # POST_MIN_INTERVAL_MIN window of now) to avoid grid-drift — but
            # "fresh" allowed post_at to be up to POST_MIN_INTERVAL_MIN
            # minutes in the PAST, so the very next post's `now - anchor`
            # check could pass after only a few more minutes instead of a
            # full interval. Real incidents 2026-09-07: two independent
            # pairs of posts went out ~3 sec and ~15 min apart this way.
            # Strict spacing between real posts matters more than keeping
            # post_at times pinned to a clean :00/:30 grid — a few minutes
            # of drift over a long backlog is cosmetic; back-to-back posts
            # are not. Round to the next 15-min mark only to avoid the
            # deadline landing on an odd second (same reasoning as
            # scheduling.py's slot rounding).
            now_actual = datetime.now(timezone.utc)
            anchor = now_actual.replace(second=0, microsecond=0) + timedelta(
                minutes=(15 - now_actual.minute % 15) % 15)
            db.set_meta("last_post_at", anchor.isoformat())
            
            if SEED_COMMENT_ENABLED and DISCUSSION_CHAT and seed_text:
                # queue the seed comment in the DB (survives restarts); the
                # discussion handler sends it when the post auto-forwards into
                # the comments group. This must be synchronous after send_message!
                db.seed_add(msg.id, seed_text)
                
            # FEATURE 3: TAG SUBSCRIPTIONS / NOTIFICATIONS
            cat = ev.get("category")
            if cat or growth.venue(ev):
                subs = growth.recipients(ev)
                if subs:
                    post_link = render._channel_post_url(msg.id)
                    title = ev.get('headline') or ev.get('title')
                    notif_text = f"🔔 <b>Событие по вашим интересам ({html.escape(cat or growth.venue(ev))}):</b>\n<a href='{post_link}'>{html.escape(title)}</a>"
                    for u_id in subs:
                        try:
                            await bot.send_message(u_id, notif_text, link_preview=False)
                            await asyncio.sleep(0.05) # prevent spam limits
                        except Exception as ne:
                            print(f"[moderator] notify failed for {u_id}: {ne}")

            await refresh_digest()
            await refresh_daily_board()
            return True
        except Exception as e:
            if sent:
                # the post IS in the channel; a later step (boards, notifications,
                # seed) failed. Report success so the event is never published again.
                print(f"[moderator] post-send step failed for #{ev['id']} (post is out): {e}")
                return True
            if claimed:
                db.set_status(ev["id"], prev_status)  # send failed: give the event back
            print(f"[moderator] publish failed #{ev['id']}: {e}")
            return False

    async def _cleanup_pin_notice(pin_result) -> None:
        """Telegram inserts a '📌 pinned a message' service post into the
        channel feed itself on every pin — notify=False only suppresses the
        push notification, not this feed entry. Harmless for an occasional
        pin, but refresh_daily_board below re-pins on every single event
        publish, so left alone this would litter the channel with a fresh
        '...pinned a message' notice all day (real feedback: this is exactly
        the clutter the daily board was meant to cut down on, not add to).

        Takes pin_message()'s own return value (the service message it just
        produced, or None if none was) rather than fetching it separately —
        bots can't browse channel history at all (iter_messages/GetHistory
        raises BotMethodInvalidError for bot accounts), so this has to use
        what pin_message() already hands back, not a follow-up lookup."""
        if not pin_result:
            return
        try:
            await bot.delete_messages(PUBLISH_CHANNEL, pin_result.id)
        except Exception as e:
            print(f"[pin] service-notice cleanup failed: {e}")

    def _get_board_msg_ids() -> list[int]:
        raw = db.get_meta("daily_board_msg_ids")
        if not raw:
            single = db.get_meta("daily_board_msg_id")
            return [int(single)] if single else []
        try:
            return [int(x) for x in raw.split(",") if x]
        except ValueError:
            return []

    def _set_board_msg_ids(ids: list[int]) -> None:
        db.set_meta("daily_board_msg_ids", ",".join(str(i) for i in ids))
        db.set_meta("daily_board_msg_id", str(ids[0]) if ids else "")

    async def _daily_subscription_button():
        username = await _bot_username()
        if username:
            return Button.url("🔔 Получать афишу утром", f"https://t.me/{username}?start=daily")
        return Button.inline("🔔 Получать афишу утром", b"daily_sub")

    async def _board_still_exists(ids: list[int]) -> bool:
        if not ids:
            return True
        try:
            messages = await bot.get_messages(PUBLISH_CHANNEL, ids=ids)
            return all(message is not None for message in messages)
        except Exception as exc:
            print(f"[boards] Telegram lookup failed: {type(exc).__name__}")
            return False

    async def _verified_event_board_links() -> tuple[str | None, str | None]:
        # The bot resolves today's board on demand, even between channel rotations.
        await _bot_username()
        today, week = render._daily_board_link(), render._digest_board_link()
        if week and not await _board_still_exists([int(week.rsplit("/", 1)[-1])]):
            week = None
        return today, week

    async def refresh_daily_board() -> None:
        """Keep today's board current by editing it in place (same approach as
        refresh_digest below) rather than deleting and re-sending it on every
        individual event publish. The delete-and-repost version kept the board
        pinned at the newest position, but it meant any link to that message —
        including a forward of it — went dead the moment the next event
        published and replaced it. One stable message id all day, updated as
        new events land, fixes that at the cost of the board's position
        drifting up the channel as other posts follow it. No-op if there's no
        board for today yet.

        Compact the public board into one pinned message. Remove stale
        continuations only after a successful edit of the first message."""
        local = datetime.now(timezone.utc) + KLD_OFFSET
        today = local.strftime("%Y-%m-%d")
        if db.get_meta("daily_board_date") != today:
            return
        # The whole day's lineup up front, not just whatever has already
        # individually published — full_plan_for_date includes pending/
        # scheduled events too, so the board reads complete from the morning
        # instead of filling in over the day. render.daily_board_text's link
        # picks each event's own channel post once it exists and falls back
        # to the source announcement until then, so links attach themselves
        # as each post actually goes out — nothing to do here for that part.
        rows = db.full_plan_for_date(today)
        chunks = [_single_day_message(rows, today)]
        board_buttons = [[await _daily_subscription_button()]]
        old_ids = _get_board_msg_ids()
        if not await _board_still_exists(old_ids):
            return
        new_ids: list[int] = []
        changed = False
        for i, chunk in enumerate(chunks):
            buttons = board_buttons if i == 0 else None
            if i < len(old_ids):
                try:
                    await bot.edit_message(PUBLISH_CHANNEL, old_ids[i], chunk,
                                            link_preview=False, buttons=buttons)
                    new_ids.append(old_ids[i])
                    continue
                except MessageNotModifiedError:
                    new_ids.append(old_ids[i])
                    continue
                except Exception as e:
                    print(f"[daily_board] edit failed for chunk {i}: {type(e).__name__}")
                    return
            try:
                msg = await bot.send_message(PUBLISH_CHANNEL, chunk, link_preview=False,
                                              silent=True, buttons=buttons)
                new_ids.append(msg.id)
                changed = True
                if i == 0:
                    pin_notice = await bot.pin_message(PUBLISH_CHANNEL, msg, notify=False)
                    await _cleanup_pin_notice(pin_notice)
            except Exception as e:
                print(f"[daily_board] send/pin failed for chunk {i}: {type(e).__name__}")
                if new_ids:
                    _set_board_msg_ids(new_ids)
                return
        # today's board shrank (events dropped) — the tail messages from a
        # previous, longer version of the board are now stale, not just
        # unchanged; drop them instead of leaving orphaned old text behind.
        stale = old_ids[len(new_ids):]
        if stale:
            try:
                await bot.delete_messages(PUBLISH_CHANNEL, stale)
            except Exception as e:
                print(f"[daily_board] cleanup of {len(stale)} stale chunk(s) failed: {e}")
        if new_ids != old_ids or changed:
            _set_board_msg_ids(new_ids)

    def _get_digest_ids() -> list[int]:
        raw = db.get_meta("digest_msg_ids")
        if not raw:
            single = db.get_meta("digest_msg_id")
            return [int(single)] if single else []
        try:
            return [int(x) for x in raw.split(",") if x]
        except ValueError:
            return []

    async def refresh_digest() -> None:
        """Rotate one curated text pin. Dated links open the complete day."""
        chunks = [_single_week_message(_chunks_html(render.digest_text(), limit=4090))]
        # the only retention mechanism a small channel has: the pinned week board
        # carries the same one-tap "send me the day's afisha every morning" button
        _digest_buttons = [[await _daily_subscription_button()]]
        old_ids = _get_digest_ids()
        if old_ids:
            try:
                stored = await bot.get_messages(PUBLISH_CHANNEL, ids=old_ids)
            except Exception as exc:
                print(f"[boards] digest lookup failed: {type(exc).__name__}")
                return
            if not stored or not stored[0]:
                return
            if any(message is None for message in stored[1:]):
                # Respect deleted continuations while letting the surviving root
                # keep rotating. The full-length version is still used by /week.
                compact = chunks[0]
                try:
                    await bot.edit_message(PUBLISH_CHANNEL, old_ids[0], compact,
                                           link_preview=False, buttons=_digest_buttons)
                except MessageNotModifiedError:
                    pass
                except Exception as exc:
                    print(f"[boards] compact digest edit failed: {type(exc).__name__}")
                return
        new_ids: list[int] = []
        for i, chunk in enumerate(chunks):
            if i < len(old_ids):
                try:
                    await bot.edit_message(PUBLISH_CHANNEL, old_ids[i], chunk, link_preview=False,
                                            buttons=_digest_buttons if i == 0 else None)
                    new_ids.append(old_ids[i])
                    continue
                except MessageNotModifiedError:
                    new_ids.append(old_ids[i])
                    continue
                except Exception as e:
                    print(f"[moderator] digest edit failed for part {i}: {type(e).__name__}")
                    return
            try:
                msg = await bot.send_message(PUBLISH_CHANNEL, chunk, link_preview=False, silent=True,
                                              buttons=_digest_buttons if i == 0 else None)
                new_ids.append(msg.id)
                if i == 0:
                    pin_notice = await bot.pin_message(PUBLISH_CHANNEL, msg, notify=False)
                    await _cleanup_pin_notice(pin_notice)
            except Exception as e:
                print(f"[moderator] digest create failed for part {i}: {type(e).__name__}")
                if new_ids:
                    db.set_meta("digest_msg_ids", ",".join(str(msg_id) for msg_id in new_ids))
                    db.set_meta("digest_msg_id", str(new_ids[0]))
                return
        stale = old_ids[len(new_ids):]
        if stale:
            try:
                await bot.delete_messages(PUBLISH_CHANNEL, stale)
            except Exception as e:
                print(f"[moderator] digest cleanup of {len(stale)} stale part(s) failed: {e}")
        if new_ids and new_ids != old_ids:
            db.set_meta("digest_msg_ids", ",".join(str(i) for i in new_ids))
            db.set_meta("digest_msg_id", str(new_ids[0]))

    def _card(ev: dict, *, session_review: bool = False) -> str:
        grand = "⚠️ похоже на ГРАНД (не ниша?) — вероятно 🗑\n" if ev.get("is_grand") else ""
        rel = ""
        try:
            if taste.enough_data():
                sc = taste.taste_score(ev.get("source"), ev.get("category"), ev.get("is_grand"))
                rel = f"🎯 релевантность: {taste.label(sc)} ({sc:.0%})\n"
        except Exception:
            pass
        try:
            rating = f"📊 рейтинг: {ranking.score(ev):.2f} (порог {RANK_MIN})\n"
        except Exception:
            rating = ""
        timing = (
            "📋 Организатор не подтверждён. Событие только для афиши.\n"
            if db.board_only_source(ev) else
            "⚠️ Дату или сеанс нужно сверить. Проверьте дату и время у площадки "
            "или билетной системой, затем нажмите «Сейчас». Автопубликация приостановлена.\n"
            if session_review else
            f"📋 {_publication_timing(ev)}\n"
        )
        return (
            f"🆕 Источник: {html.escape(ev['source'])}\n"
            f"{timing}"
            f"{rating}{rel}{grand}\n"
            f"{render.fmt(ev)}"
        )

    def _buttons(row_id: int):
        return [
            [Button.inline("✅ Сейчас", f"ok:{row_id}".encode()),
             Button.inline("✏️ Править", f"ed:{row_id}".encode())],
            [Button.inline("🕒 Отложить", f"sc:{row_id}".encode()),
             Button.inline("🗑 Пропустить", f"no:{row_id}".encode())],
        ]

    def _sched_buttons(row_id: int):
        r = row_id
        return [
            [Button.inline("+1 ч", f"at:{r}:+60".encode()),
             Button.inline("+3 ч", f"at:{r}:+180".encode())],
            [Button.inline("Сегодня 18:00", f"at:{r}:t18".encode()),
             Button.inline("Завтра 10:00", f"at:{r}:m10".encode())],
            [Button.inline("Завтра 12:00", f"at:{r}:m12".encode()),
             Button.inline("Завтра 18:00", f"at:{r}:m18".encode())],
            [Button.inline("✍️ Своё время", f"atc:{r}".encode()),
             Button.inline("← назад", f"bk:{r}".encode())],
        ]

    cards_in_flight: set[int] = set()

    async def send_card(ev: dict) -> None:
        row_id = ev["id"]
        if row_id in cards_in_flight:
            return
        cards_in_flight.add(row_id)
        try:
            from pathlib import Path
            session_review = scheduling.needs_session_review(ev)
            card = _card(ev, session_review=session_review)
            path = ev.get("media_path")
            if path and Path(path).is_file():
                try:
                    await bot.send_file(MOD_CHAT, path, caption=card,
                                        buttons=_buttons(ev["id"]))
                except (ValueError, OSError, errors.MediaInvalidError,
                        errors.MediaCaptionTooLongError, errors.PhotoInvalidDimensionsError):
                    await bot.send_message(MOD_CHAT, card, buttons=_buttons(ev["id"]),
                                           link_preview=False)
            else:
                await bot.send_message(MOD_CHAT, card, buttons=_buttons(ev["id"]),
                                       link_preview=False)
            db.mark_carded(ev["id"])  # so a restart won't re-card it
            if session_review:
                db.set_meta(f"session_review_card:{ev['id']}", "1")
        except Exception as e:
            print(f"[moderator] send card #{ev['id']} failed: {e}")
        finally:
            cards_in_flight.discard(row_id)

    # ---- scheduling helpers ------------------------------------------------

    async def _autopost_ready(ev: dict) -> bool:
        if (db.board_only_source(ev) or scheduling.is_personal_gathering(ev) or scheduling.thin_single(ev)
                or scheduling.too_late_for_autopost(ev, datetime.now(timezone.utc))):
            return False
        if not scheduling.needs_session_review(ev):
            return True
        if not db.get_meta(f"session_review_card:{ev['id']}"):
            await send_card(ev)
        return False

    def _in_quiet(local: datetime) -> bool:
        h = local.hour
        if QUIET_START_HOUR <= QUIET_END_HOUR:
            return QUIET_START_HOUR <= h < QUIET_END_HOUR
        return h >= QUIET_START_HOUR or h < QUIET_END_HOUR  # wraps midnight

    def _can_post(now: datetime) -> bool:
        last = db.get_meta("last_post_at")
        if not last:
            return True
        try:
            return now - datetime.fromisoformat(last) >= timedelta(minutes=POST_MIN_INTERVAL_MIN)
        except Exception:
            return True

    async def _maybe_weekly_pick(local: datetime, now: datetime) -> None:
        """Thursday from 12:00: one 'Выбор недели' post — the best event of the next
        7 days by ranking.py, in the regular post format with a header. A repeatable
        format a subscriber can expect beats a random stream of posts."""
        if local.weekday() != 3 or local.hour < 12:
            return
        iso = local.isocalendar()
        week = f"{iso[0]}-W{iso[1]:02d}"
        if db.get_meta("last_weekly_pick") == week or _in_quiet(local) or not _can_post(now):
            return
        today = local.date().isoformat()
        horizon = (local.date() + timedelta(days=7)).isoformat()
        cands = [e for e in db.list_pending(600)
                 if e.get("carded") and e.get("date") and today < e["date"] <= horizon and not e.get("is_grand")
                 and not config.is_solo_banned(e) and scheduling.has_details(e)
                 and not scheduling.has_ended(e, now) and not scheduling.reg_deadline_passed(e, now)]
        if not cands:
            return
        await ranking.prefetch_interest(cands, now, limit=12)
        recent = ranking.recent_posts()
        for best in sorted(cands, key=lambda e: ranking.score(e, now, recent), reverse=True):
            if editorial.bias(best) < 0 or not await _autopost_ready(best):
                continue
            best["_pick"] = True
            if await publish(best):
                db.set_meta("last_weekly_pick", week)
                print(f"[scheduler] weekly pick posted: #{best['id']} {best.get('title')!r}")
            break

    async def _maybe_evening_tomorrow(local: datetime, now: datetime) -> None:
        """Every evening (19:00-21:30, once a day): one post about the best event of
        TOMORROW, so the channel has a reason to be opened in the evening and people
        can still plan. Outside the daily cap (the interval, quiet hours and the
        minimum lead time still apply), header «Завтра»."""
        if local.hour < 19 or (local.hour == 21 and local.minute > 30) or local.hour >= 22:
            return
        today = local.date().isoformat()
        if db.get_meta("last_evening_post") == today or _in_quiet(local) or not _can_post(now):
            return
        tomorrow = (local.date() + timedelta(days=1)).isoformat()
        cands = [e for e in db.list_pending(600)
                 if e.get("date") == tomorrow and not e.get("is_grand") and not config.is_solo_banned(e)
                 and scheduling.has_details(e) and not scheduling.reg_deadline_passed(e, now)]
        if not cands:
            return
        recent = ranking.recent_posts()
        for best in sorted(cands, key=lambda e: ranking.score(e, now, recent), reverse=True):
            if not await _autopost_ready(best):
                continue
            best["_tomorrow"] = True
            if await publish(best):
                db.set_meta("last_evening_post", today)
                print(f"[scheduler] evening 'tomorrow' post: #{best['id']} {best.get('title')!r}")
            break

    async def _send_roundup_with_cover(slug: str, theme: str, items: list[dict], text: str, *,
                                       target=None, force: bool = False) -> None:
        """Send a curated roundup as a cohesive 5-card Nano Banana photo album (media group)
        with the lineup + links as caption on the first slide."""
        dest = target if target is not None else PUBLISH_CHANNEL
        if slug.startswith("free-") and target is None:
            ids = []
            for part in _chunks_html(text, limit=4090):
                msg = await bot.send_message(dest, part, link_preview=False)
                ids.append(msg.id)
                db.set_meta(slug, ",".join(map(str, ids)))
            return
        cards: list = []
        if AUTO_COVERS and items:
            import covers
            try:
                cards = await covers.generate_roundup_album(slug, theme, items, force=force)
            except Exception as exc:
                print(f"[roundup] album generation failed for {slug}: {type(exc).__name__}")
        chunks = _chunks_html(text, limit=4090)
        if cards:
            files = [str(p) for p in cards]
            if len(chunks) == 1 and _visible_len(chunks[0]) <= 1020:
                captions = [chunks[0]] + [""] * (len(files) - 1)
                await bot.send_file(dest, files, caption=captions)
                return
            await bot.send_file(dest, files)
        for chunk in chunks:
            await bot.send_message(dest, chunk, link_preview=False)

    async def _maybe_weekend_top(local: datetime, now: datetime) -> None:
        """Friday from 11:00: curated top-5 picks for Saturday & Sunday with an editorial cover."""
        if not WEEKEND_TOP_ENABLED or local.weekday() != 4 or local.hour < 11:
            return
        iso = local.isocalendar()
        week = f"{iso[0]}-W{iso[1]:02d}"
        if db.get_meta("last_weekend_top") == week or _in_quiet(local) or not _can_post(now):
            return
        sat, sun = render.weekend_dates(local.date())
        cands = [
            e for e in render.board_safe(db.upcoming(limit=300, days=7, start_date=sat))
            if e.get("date") and e["date"] <= sun
            and (e.get("date_end") or e["date"]) >= sat
            and not e.get("is_grand") and not config.is_solo_banned(e)
            and scheduling.has_details(e)
        ]
        if len(cands) < 3:
            return
        recent = ranking.recent_posts()
        cands.sort(key=lambda e: ranking.score(e, now, recent), reverse=True)
        top = editorial.picks([ev for ev in cands if editorial.available(ev, now)], 5)
        if len(top) < 3:
            return
        text = render.weekend_top_text(top, sat, sun)
        if _visible_len(text) > 1000:
            text = render.weekend_top_text(top, sat, sun, compact=True)
        await _send_roundup_with_cover(f"weekend-{week}", "Куда на выходные в Калининграде", top, text)
        db.set_meta("last_weekend_top", week)
        db.set_meta("last_post_at", now.isoformat())
        print(f"[scheduler] weekend top posted ({len(top)} events)")

    async def _maybe_free_roundup(local: datetime, now: datetime) -> None:
        """Wednesday from 12:00: curated roundup of free / donation events for the next 7 days."""
        if not FREE_ROUNDUP_ENABLED or local.weekday() != 2 or local.hour < 12:
            return
        iso = local.isocalendar()
        week = f"{iso[0]}-W{iso[1]:02d}"
        if db.get_meta(f"free-{week}") or db.get_meta("last_free_roundup") == week or _in_quiet(local) or not _can_post(now):
            return
        free_rows = render.free_roundup_rows(now)
        if len(free_rows) < 3:
            return
        text = render.free_roundup_text(free_rows)
        await _send_roundup_with_cover(f"free-{week}", "Бесплатные события недели в Калининграде", free_rows[:5], text)
        db.set_meta("last_free_roundup", week)
        db.set_meta("last_post_at", now.isoformat())
        print(f"[scheduler] free roundup posted ({len(free_rows)} events)")

    async def _send_due_reminders(now: datetime) -> None:
        for rem in db.due_reminders(now.isoformat()):
            if (rem.get("status") not in ("pending", "scheduled", "posted")
                    or not rem.get("time") or scheduling.has_ended(rem, now)):
                db.mark_reminder_sent(rem["reminder_id"])
                continue
            title = html.escape(rem.get("headline") or rem.get("title") or "Событие")
            when = html.escape(render.human_range(rem.get("date"), rem.get("date_end"), rem.get("time")))
            lines = [f"⏰ <b>Скоро начнётся: {title}</b>", f"🗓 {when}"]
            if rem.get("place"):
                lines.append(f'📍 <a href="{html.escape(render.maps_link(rem["place"]))}">{html.escape(rem["place"])}</a>')
            link = render._digest_link(rem)
            if link:
                lines.append(f'🔗 <a href="{html.escape(link)}">подробнее</a>')
            try:
                await bot.send_message(rem["user_id"], "\n".join(lines), link_preview=False)
            except (errors.UserIsBlockedError, errors.InputUserDeactivatedError, errors.PeerIdInvalidError):
                db.mark_reminder_sent(rem["reminder_id"])
            except Exception as exc:
                print(f"[reminders] DM to {rem['user_id']} failed: {type(exc).__name__}")
            else:
                db.mark_reminder_sent(rem["reminder_id"])

    # ---- background workers ------------------------------------------------

    async def moderation_worker():
        loop = asyncio.get_running_loop()
        retry_at: dict[int, float] = {}
        scan_at = 0.0

        async def deliver(row_id: int) -> None:
            if retry_at.get(row_id, 0) > loop.time():
                return
            ev = db.get(row_id)
            if ev and ev["status"] == "pending" and not ev.get("carded"):
                await send_card(ev)
                current = db.get(row_id)
                if current and not current.get("carded"):
                    retry_at[row_id] = loop.time() + 180

        while True:
            try:
                if loop.time() >= scan_at:
                    scan_at = loop.time() + 60
                    retry_at = {rid: until for rid, until in retry_at.items() if until > loop.time()}
                    for ev in db.list_uncarded(limit=500):
                        await deliver(ev["id"])
                try:
                    row_id = await asyncio.wait_for(pending_queue.get(), timeout=15)
                except TimeoutError:
                    continue
                await deliver(row_id)
            except Exception as e:
                print(f"[moderation_worker] failed: {e}")
                await asyncio.sleep(5)

    LLM_OUTAGE_DEBOUNCE_SEC = 1200  # a single flaky call shouldn't page you — only
    # a gateway that's STILL down a tick or two later is a real outage

    async def _check_llm_outage() -> None:
        """llm.py stamps meta['llm_outage_since'] the moment every gateway stops
        responding, and clears it the moment one replies again. Surface both
        edges to the mod chat instead of waiting for the once-a-day heartbeat —
        a dead LLM silently drops every new event into dead-letter until someone
        notices. Debounced twice: LLM_OUTAGE_DEBOUNCE_SEC before the 'down' alert
        even fires (skips single-item blips that self-resolve next tick), and
        'llm_outage_alerted' so it's one message per outage, not one per tick."""
        since = db.get_meta("llm_outage_since")
        alerted = db.get_meta("llm_outage_alerted")
        if since and since != alerted:
            try:
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(since)).total_seconds()
            except Exception:
                age = LLM_OUTAGE_DEBOUNCE_SEC  # malformed timestamp — don't block on it
            if age < LLM_OUTAGE_DEBOUNCE_SEC:
                return  # still within the grace window — wait for the next tick
            db.set_meta("llm_outage_alerted", since)
            last = db.get_meta("llm_outage_last_alert_at")
            try:
                if last and (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() < 4 * 3600:
                    return  # flapping: at most one 'down' alert per 4 h
            except Exception:
                pass
            db.set_meta("llm_outage_last_alert_at", datetime.now(timezone.utc).isoformat())
            db.set_meta("llm_outage_recover_notify", "1")
            try:
                await bot.send_message(
                    MOD_CHAT,
                    f"🔴 LLM недоступен (все шлюзы) с {_local(since)}. "
                    f"Новые события копятся в dead-letter, ничего не публикуется. "
                    f"Проверь баланс/ключ шлюза.",
                    link_preview=False)
            except Exception as e:
                print(f"[llm-alert] failed: {e}")
        elif not since and alerted:
            db.set_meta("llm_outage_alerted", "")
            if db.get_meta("llm_outage_recover_notify") != "1":
                return
            db.set_meta("llm_outage_recover_notify", "")
            try:
                await bot.send_message(MOD_CHAT, "🟢 LLM снова отвечает.", link_preview=False, silent=True)
            except Exception as e:
                print(f"[llm-alert] failed: {e}")

    async def _check_stuck_posting() -> None:
        """An event left in status 'posting' means the bot died between taking it and
        recording it: the post may or may not be in the channel. Never auto-retry
        (that is how a double post happens); tell the moderator once."""
        stuck = [e for e in db.stuck_posting() if db.get_meta(f"stuck_alerted:{e['id']}") != "1"]
        for e in stuck:
            db.set_meta(f"stuck_alerted:{e['id']}", "1")
            try:
                await bot.send_message(
                    MOD_CHAT,
                    f"⚠️ #{e['id']} «{(e.get('title') or '')[:60]}» завис в статусе «публикуется». "
                    f"Проверь канал: если поста нет, верни событие в очередь вручную.", link_preview=False)
            except Exception as err:
                print(f"[stuck] alert failed: {err}")

    async def scheduler_worker():
        while True:
            await asyncio.sleep(SCHEDULER_TICK_SEC)
            try:
                now = datetime.now(timezone.utc)
                local = now + KLD_OFFSET
                db.set_meta("scheduler_tick_at", now.isoformat())  # read by watchdog.py (outside process)
                await _check_llm_outage()
                await _check_stuck_posting()
                await _send_due_reminders(now)
                if not channel_features.reserved(local.date()):
                    await _maybe_weekly_pick(local, now)
                    await _maybe_weekend_top(local, now)
                    await _maybe_free_roundup(local, now)
                if not _in_quiet(local) and _can_post(now):
                    await channel_features.maybe_topic(bot, local, now)
                await _maybe_evening_tomorrow(local, now)
                # events whose date has passed leave the queue (hourly)
                _hour_key = local.strftime("%Y-%m-%d %H")
                if db.get_meta("last_past_sweep") != _hour_key:
                    db.set_meta("last_past_sweep", _hour_key)
                    _n = db.reject_past(local.date().isoformat())
                    if _n:
                        print(f"[scheduler] {_n} past event(s) removed from the queue")

                # GUARANTEE every incoming event ends up on the schedule: any dated,
                # non-grand pending event that somehow has no post_at (a path that
                # skipped the reader autopilot, a past post_at cleanup, etc.) gets an
                # auto-slot here, exactly like the reader does. Status stays pending,
                # so its card still lets you 🗑 before it fires. Only future events —
                # past-dated leftovers are left alone. Place-less events wait here
                # too (has_details) — this same tick is what re-slots them the
                # moment a fuller duplicate/edit fills the venue in.
                import scheduling
                from config import AUTOPILOT_MIN
                from reader import _TOPIC_CAPS, _topic_publish_day_count
                today = local.date().isoformat()
                for ev in db.list_pending(300):
                    if (ev.get("post_at") or ev.get("is_grand") or config.is_solo_banned(ev)
                            or db.board_only_source(ev) or not scheduling.has_details(ev)):
                        continue
                    score = taste.taste_score(ev.get("source"), ev.get("category"), ev.get("is_grand"))
                    if taste.enough_data() and score < AUTOPILOT_MIN:
                        continue
                    d = ev.get("date")
                    if not d or d < today:
                        continue
                    # Held from slot-decision through the DB write — another
                    # background worker (dead-letter recovery, live reader
                    # autopilot) could otherwise compute the same "free" slot
                    # concurrently before either commits (real incident 2026-09-07).
                    async with scheduling.SLOT_LOCK:
                        slot = scheduling.optimal_slot(ev, urgent=ev.get("limited_slots"))
                        if slot is None:
                            # no POST_MIN_INTERVAL_MIN-respecting slot before the event
                            # starts — drop it rather than force a colliding slot.
                            continue
                        slot_local_day = (slot + KLD_OFFSET).date().isoformat()
                        # same per-topic daily cap as reader.py's initial autopilot —
                        # this catch-up loop re-slots events that missed that first
                        # pass (e.g. low taste score at ingest time), and without the
                        # same check here they'd bypass the cap entirely once caught up.
                        if any(matcher(ev)
                               and _topic_publish_day_count(matcher, slot_local_day) >= cap
                               for name, matcher, cap in _TOPIC_CAPS):
                            continue
                        db.set_post_at(ev["id"], slot.isoformat())
                    print(f"[scheduler] auto-slotted #{ev['id']} → {slot.isoformat()}: "
                          f"{ev.get('headline') or ev.get('title')}")

                # user-scheduled posts fire at their exact time, honored even in
                # quiet hours (you picked the time on purpose) — but NOT ignoring
                # the POST_MIN_INTERVAL_MIN throttle anymore: that used to be an
                # intentional exception ("you picked this time, always honor it"),
                # but it let a manually/reschedule.py-scheduled post fire within
                # minutes of an autopilot post that had just gone out moments
                # earlier (real incident 2026-09-07: 21:00 → 21:30, only 30 min
                # apart). Strict spacing between ANY two real posts has no
                # exceptions now — a scheduled post just waits its turn like
                # everything else if the interval hasn't elapsed yet.
                for ev in db.due_scheduled(now.isoformat()):
                    if config.is_solo_banned(ev) or db.board_only_source(ev):
                        db.set_status(ev["id"], "pending")  # routine class: board only, no own post
                        continue
                    if scheduling.has_ended(ev, now):
                        db.set_status(ev["id"], "rejected")
                        print(f"[scheduler] #{ev['id']} уже прошло, отменил пост: "
                              f"{ev.get('headline') or ev.get('title')}")
                        continue
                    if scheduling.reg_deadline_passed(ev, now):
                        db.set_status(ev["id"], "rejected")
                        print(f"[scheduler] #{ev['id']} срок заявки уже прошёл, "
                              f"отменил пост: {ev.get('headline') or ev.get('title')}")
                        continue
                    if not _can_post(datetime.now(timezone.utc)):
                        break  # still throttled — try the rest again next tick
                    if await publish(ev):
                        print(f"[scheduler] scheduled-posted #{ev['id']}: {ev.get('headline')}")

                # a downtime (bot offline past post_at AND past the event itself)
                # can leave stale entries queued — drop those regardless of quiet
                # hours/throttle, since waiting doesn't help something already over.
                # Same for a passed reg_deadline: a post that sat long enough can
                # otherwise fire promoting a signup window that's already closed
                # (real incident — LEAD_DAYS anchors to the event date, not this).
                due = db.due_for_posting(now.isoformat())
                fresh = []
                for ev in due:
                    if config.is_solo_banned(ev):
                        continue  # routine class: stays on the boards, never its own post
                    if scheduling.has_ended(ev, now):
                        db.set_status(ev["id"], "rejected")
                        print(f"[scheduler] #{ev['id']} уже прошло, отменил пост: "
                              f"{ev.get('headline') or ev.get('title')}")
                    elif scheduling.reg_deadline_passed(ev, now):
                        db.set_status(ev["id"], "rejected")
                        print(f"[scheduler] #{ev['id']} срок заявки уже прошёл, "
                              f"отменил пост: {ev.get('headline') or ev.get('title')}")
                    else:
                        fresh.append(ev)

                # among everything already due, an event starting soon jumps ahead
                # of older-but-not-time-critical backlog (a book club next week
                # shouldn't hold up a dance meetup happening tonight). Within the
                # non-urgent bucket, prefer the higher taste_score candidate over
                # strict FIFO — added 2026-08-29: with posting now throttled to a
                # handful/day against a much larger daily intake, most of "due"
                # is genuinely competing for the same few slots, and picking
                # whichever happened to arrive first (pure FIFO) has nothing to
                # do with which one's actually worth publishing. taste_score
                # already exists for the autopilot go/no-go gate; reusing it here
                # as a ranking signal is free (no new LLM calls, no new state).
                # Falls back to plain FIFO automatically before taste.enough_data()
                # (score is meaningless/cold-start then) or when scores tie.
                def _urgent(ev):
                    start = scheduling._start_utc(ev)
                    # urgent = starts within the next 24 h. An event that has ALREADY started (a
                    # festival running until January) is not urgent: it used to jump the queue
                    # and take the day's first slot ahead of better events.
                    return start is not None and timedelta(0) <= start - now <= timedelta(hours=URGENT_WINDOW_HOURS)
                _recent = ranking.recent_posts() if RANK_PULL else None

                def _priority(ev):
                    if _urgent(ev):
                        return (0, -ranking.score(ev, now, _recent), scheduling._start_utc(ev))
                    if RANK_PULL:
                        return (1, -ranking.score(ev, now, _recent), "")
                    rank_score = 0.0
                    if taste.enough_data():
                        rank_score = -taste.taste_score(ev.get("source"), ev.get("category"), ev.get("is_grand"))
                    return (1, rank_score, ev.get("post_at") or "")

                # auto-window (untouched) posts respect quiet hours + ≤1/interval
                if _in_quiet(local) or not _can_post(now):
                    continue
                # RANK_PULL: the slot goes to the BEST event among everything whose
                # announce window is open (ranking.py), not to whichever happened to
                # be planned first. Below RANK_MIN a non-urgent event is not
                # auto-posted at all: it still shows on the afisha boards.
                if RANK_PULL:
                    _seen = {e["id"] for e in fresh}
                    for e in ranking.open_candidates(now, _seen):
                        if not scheduling.has_ended(e, now) and not scheduling.reg_deadline_passed(e, now):
                            fresh.append(e)
                    await ranking.prefetch_interest([e for e in fresh if not _urgent(e)], now)
                    if RANK_MIN > 0:
                        fresh = [e for e in fresh if (_urgent(e) and editorial.bias(e) >= 0) or ranking.score(e, now, _recent) >= RANK_MIN]
                fresh = [e for e in fresh if not scheduling.too_late_for_autopost(e, now)]
                fresh.sort(key=_priority)
                # daily ceiling: once DAILY_CAP posts went out today, only events
                # starting soon (priority bucket 0) may still fire; the rest wait
                # for tomorrow instead of flooding the channel.
                _posted_today = db.count_posted_on_local_day(today, TZ_OFFSET_HOURS) + int(db.get_meta("last_topic_day") == today)
                if DAILY_CAP > 0 and _posted_today >= DAILY_CAP:
                    # past the cap only ONE urgent event (starts within 24 h) may still go out
                    fresh = [e for e in fresh if _urgent(e)] if _posted_today < DAILY_CAP + 1 else []
                if fresh:
                    # planning-time topic caps (reader.py) bucket by the PLANNED
                    # post_at day — but this ≤1/150min gate can back up a "due"
                    # backlog for hours, so an event planned for one day can
                    # actually fire on a different real day, silently busting
                    # the cap (real incident: 4 NAMASTE-place posts landed on
                    # the same real calendar day despite each being planned for
                    # a different one). Re-check against the REAL send day
                    # (posted_at) right here, skipping any candidate that would
                    # bust its cap today and trying the next-best one instead.
                    from reader import _TOPIC_CAPS, _topic_posted_today_count
                    attempts = 0
                    for ev in fresh:
                        if any(matcher(ev) and _topic_posted_today_count(matcher, today) >= cap
                               for name, matcher, cap in _TOPIC_CAPS):
                            continue
                        if not await _autopost_ready(ev):
                            continue
                        attempts += 1
                        if await publish(ev):
                            print(f"[scheduler] auto-posted #{ev['id']}: {ev.get('headline')}")
                            break
                        # one failing event must not block the rest of the queue:
                        # try the next candidate, at most 3 per tick
                        if attempts >= 3:
                            break
            except Exception as e:
                print(f"[scheduler_worker] crashed: {e}")

    async def programme_worker():
        import programme
        while reader_client:
            try:
                changed = await programme.fill(reader_client)
                if changed:
                    print("[programme] confirmed starts", [x[0] for x in changed])
                    # The normal board workers edit the pins on their next tick.
            except Exception as exc:
                print("[programme]",type(exc).__name__)
            await asyncio.sleep(3600)

    async def digest_worker():
        while True:
            try:
                await refresh_digest()
                await channel_features.refresh_free(bot, _chunks_html)
                await channel_features.refresh_topics(bot, now=datetime.now(timezone.utc))
            except Exception as exc:
                print(f"[boards] weekly refresh failed: {exc}")
            await asyncio.sleep(min(DIGEST_REFRESH_MIN * 60, 300))

    async def _send_daily_digest_dms(today: str) -> None:
        """DM the day's board to everyone subscribed via the button/`/daily`.
        Called once per day, right as the date flips over in daily_board_worker
        — before refresh_daily_board has necessarily populated the day's full
        lineup, but full_plan_for_date already includes pending/scheduled
        events, so the digest reads complete from the first send, same as the
        channel board. A user who's blocked the bot (or never started a chat
        with it) fails silently per-user rather than aborting the whole run."""
        user_ids = db.get_users_for_category(_DAILY_DIGEST_CAT)
        if not user_ids:
            return
        rows = db.full_plan_for_date(today)
        default_chunks = _chunks_html(render.daily_board_text(rows, today), limit=4090)
        for uid in user_ids:
            favs = [c for c in db.get_user_subs(uid) if not c.startswith("_")]
            chunks = (_chunks_html(render.daily_board_text(rows, today, favorite_categories=favs), limit=4090)
                      if favs else default_chunks)
            try:
                for chunk in chunks:
                    await bot.send_message(uid, chunk, link_preview=False)
            except Exception as e:
                print(f"[daily_digest] DM to {uid} failed, skipping: {e}")

    async def daily_board_worker():
        """Keep exactly one 'today' board pinned in the channel at all times,
        one flipping straight into the next — NOT gated to the morning hour:
        an earlier version unpinned yesterday's board at midnight but waited
        until DAILY_BOARD_HOUR to pin today's, leaving the channel with no
        board at all for hours overnight (real incident, user-reported). The
        DM digest to subscribers is a separate concern with its own gate
        (daily_digest_sent_date below) — that one SHOULD wait for the
        morning, since nobody wants a channel-board DM at 00:00."""
        first_pass = True
        while True:
            # no 10-minute wait before the very first pass: after every restart the
            # board used to stay missing for up to ten minutes
            if not first_pass:
                await asyncio.sleep(600)
            first_pass = False
            try:
                local = datetime.now(timezone.utc) + KLD_OFFSET
                today = local.strftime("%Y-%m-%d")

                board_date = db.get_meta("daily_board_date")
                board_msg_id = db.get_meta("daily_board_msg_id")
                if board_date and board_date != today and board_msg_id:
                    # only chunk 0 is ever pinned (see refresh_daily_board).
                    try:
                        await bot.unpin_message(PUBLISH_CHANNEL, int(board_msg_id))
                    except Exception as e:
                        print(f"[daily_board] unpin failed: {e}")
                    # Delete yesterday's board (all chunks, not just the
                    # pinned one) right here instead of leaving it — it was
                    # "left for cleanup_worker's normal age-based sweep" before,
                    # but cleanup_worker only ever looks at the events/dvizhi
                    # tables, never this meta-stored id, so these boards were
                    # never actually getting cleaned up at all (found 2026-08-
                    # 29, same day as the events/dvizhi cleanup gaps — a
                    # channel scroll-back still had old daily boards sitting
                    # unpinned but very much present). Safe to delete outright
                    # here rather than defer: it's always fresh (yesterday's),
                    # well within any deletion window, unlike the age-gated
                    # events/dvizhi sweep.
                    old_board_ids = _get_board_msg_ids()
                    if old_board_ids:
                        deleter = reader_client or bot
                        try:
                            await deleter.delete_messages(PUBLISH_CHANNEL, old_board_ids)
                        except Exception as e:
                            print(f"[daily_board] delete of old board failed: {e}")
                    db.set_meta("daily_board_msg_id", "")
                    db.set_meta("daily_board_msg_ids", "")
                    db.set_meta("daily_board_date", "")

                if db.get_meta("daily_board_date") != today:
                    # Set the date first so refresh_daily_board() (which
                    # no-ops unless daily_board_date == today) actually sends.
                    db.set_meta("daily_board_date", today)

                if (local.hour >= DAILY_BOARD_HOUR
                        and db.get_meta("daily_digest_sent_date") != today):
                    db.set_meta("daily_digest_sent_date", today)
                    await _send_daily_digest_dms(today)

                # Refresh every tick, not just at creation: the board now
                # shows the whole day's lineup up front (full_plan_for_date),
                # including events that haven't published yet — those get
                # added by the reader mid-day with nothing else prompting a
                # refresh, and one that later gets rejected needs the board
                # to drop it too. edit_message no-ops harmlessly (caught
                # MessageNotModifiedError) when nothing actually changed.
                await refresh_daily_board()
            except Exception as e:
                print(f"[daily_board_worker] crashed: {e}")

    async def evening_preview_worker():
        """Each evening, send the FULL next day's plan to MOD_CHAT — including
        events whose own individual channel post hasn't fired yet, as long as
        they're already composed (see db.full_plan_for_date) — real lead time
        to hand-build a poster image for tomorrow before tomorrow starts,
        instead of only knowing what's on once tomorrow's own posts land."""
        while True:
            await asyncio.sleep(600)
            try:
                local = datetime.now(timezone.utc) + KLD_OFFSET
                tomorrow = (local.date() + timedelta(days=1)).isoformat()
                if local.hour < EVENING_PREVIEW_HOUR or db.get_meta("evening_preview_date") == tomorrow:
                    continue
                rows = db.full_plan_for_date(tomorrow)
                text = render.evening_preview_text(rows, tomorrow)
                groups: dict[str, list[dict]] = {}
                for ev in rows:
                    if ev.get("date") == tomorrow and ev.get("time") and not ev.get("date_end"):
                        groups.setdefault(ev["time"], []).append(ev)
                if groups:
                    time, options = max(groups.items(), key=lambda group: len(group[1]))
                    if 3 <= len(options) <= 5:
                        lines = [f"<b>Черновик подборки · {len(options)} событий на {html.escape(time)}</b>",
                                 "Перед выпуском сверь дату, время, место и вход по анонсам и подтверди адреса."]
                        for ev in options:
                            title = html.escape(ev.get("headline") or ev.get("title") or "")
                            url = ev.get("source_url") or ev.get("url")
                            if url and url.startswith(("https://", "http://")):
                                title = f'<a href="{html.escape(url, quote=True)}">{title}</a>'
                            facts = " · ".join(str(v) for v in (ev.get("place"), ev.get("price"), ev.get("reg_info")) if v)
                            lines.append(f"#{ev['id']} {title} — {html.escape(facts)}")
                        text += "\n\n" + "\n".join(lines)
                for chunk in _chunks_html(text, limit=4090):
                    await bot.send_message(MOD_CHAT, chunk, link_preview=False)
                db.set_meta("evening_preview_date", tomorrow)
            except Exception as e:
                print(f"[evening_preview_worker] crashed: {e}")

    async def deadletter_worker():
        """Retry posts that hit an LLM outage; once it recovers they flow in
        normally so an outage never permanently loses an event. A dead-lettered
        post may itself contain several unrelated events (a digest) — recover
        all of them, not just one."""
        from datetime import date as _date
        from normalizer import normalize_all_chunked
        from reader import _find_duplicate, feed_media, _TOPIC_CAPS, _topic_publish_day_count
        from composer import compose
        import scheduling
        while True:
          try:
            rows = db.deadletter_all(20)
            for r in rows:
                local_today = (datetime.now(timezone.utc) + KLD_OFFSET).date()
                try:
                    pd = _date.fromisoformat(r["post_date"]) if r.get("post_date") else local_today
                except Exception:
                    pd = local_today
                try:
                    events = await normalize_all_chunked(r["raw_text"], r["source"], pd)
                except llm.LLMUnavailable:
                    # NOT necessarily a real outage — a single post can deterministically
                    # fail to parse every time (a genuine LLM generation quirk, not the
                    # gateway being down) while everything else parses fine. Don't let one
                    # stuck row block the rest of the batch every tick forever; cap its
                    # retries and drop it once clearly hopeless.
                    #
                    # BUT: only count a try when the gateway is otherwise healthy. A real
                    # incident — an outage lasting a few hours — hit 5 retries (10 min
                    # apart) on every single dead-lettered post regardless of source, and
                    # every one got dropped as "hopeless" the moment the cap tripped, even
                    # though none of them were actually unparseable — they just never got
                    # a single attempt while the gateway was up. Skip the bump entirely
                    # while db's outage flag is active so downtime never burns retries.
                    if db.get_meta("llm_outage_since"):
                        continue
                    db.deadletter_bump(r["id"])
                    tries = (r["tries"] or 0) + 1
                    if tries >= 5:
                        db.deadletter_hold(r["id"])
                        print(f"[deadletter] #{r['id']} ({r['source']}) помещён на ручную проверку")
                    continue
                except Exception as e:
                    db.deadletter_bump(r["id"])
                    if (r["tries"] or 0) + 1 >= 5:
                        db.deadletter_hold(r["id"])
                    print(f"[deadletter] parse failed for #{r['id']}: {type(e).__name__}")
                    continue
                recovered = True
                horizon = ((datetime.now(timezone.utc) + KLD_OFFSET).date() + timedelta(days=HORIZON_DAYS)).isoformat()
                for i, ev in enumerate(events):
                    if scheduling.is_personal_gathering(ev):
                        continue  # personal "looking for company" ad, not an event
                    if ev.get("almost_full"):
                        continue  # source says almost no spots left — not for everyone
                    if AUTO_REJECT_GRAND and ev.get("is_grand"):
                        continue
                    if not ev.get("in_city"):
                        continue
                    # a dead-lettered post can sit for a while before the gateway
                    # recovers — re-check horizon/already-passed here too, exactly
                    # like the live reader path, so a stale outage backlog can't
                    # surface a "come to this" card for something already over.
                    if ev.get("date"):
                        if ev["date"] > horizon:
                            continue
                        if scheduling.has_ended(ev):
                            continue
                    if db.exists(ev["dedup_hash"]) or _find_duplicate(ev):
                        continue
                    try:
                        ev["source_url"] = r.get("source_url")
                        ev["official_chat_announcement"] = r.get("official_chat_announcement", 0)
                        ev["media_path"] = feed_media(r.get("media_path")) if len(events) == 1 else None
                        ev["headline"], ev["body"] = await compose(ev)
                        ev["post_at"] = None
                        # Held from slot-decision through the DB write — the live
                        # reader autopilot / catch-up re-slotter run as separate
                        # asyncio tasks and could otherwise compute the same
                        # "free" slot concurrently (real incident 2026-09-07).
                        async with scheduling.SLOT_LOCK:
                            if ev.get("date") and scheduling.has_details(ev) and not db.board_only_source(ev):
                                slot = scheduling.optimal_slot(ev, urgent=ev.get("limited_slots"))
                                if slot is not None:
                                    slot_local_day = (slot + KLD_OFFSET).date().isoformat()
                                    # Same topic-flooding guard as the live reader path
                                    # and the catch-up scheduler loop — a dead-letter
                                    # backlog recovering all at once (real incident:
                                    # 487 posts after an outage) can otherwise dump a
                                    # whole day's worth of one recurring topic (NAMASTE
                                    # yoga classes) with nothing capping it, since this
                                    # third insertion path never had the check at all.
                                    if any(matcher(ev)
                                           and _topic_publish_day_count(matcher, slot_local_day) >= cap
                                           for name, matcher, cap in _TOPIC_CAPS):
                                        continue
                                    ev["post_at"] = slot.isoformat()
                                # else: no interval-respecting slot before the event —
                                # leave post_at=None so it lands in the "needs manual
                                # attention" bucket instead of forcing a collision.
                            rid = db.insert_pending(ev)
                        if rid > 0:
                            print(f"[deadletter] recovered #{rid}: {ev.get('title')}")
                            await pending_queue.put(rid)
                    except Exception as e:
                        recovered = False
                        print(f"[deadletter] failed to recover one event from #{r['id']}: {e}")
                if recovered:
                    db.deadletter_delete(r["id"])
                else:
                    db.deadletter_bump(r["id"])
                    if (r["tries"] or 0) + 1 >= 5:
                        print(f"[deadletter] #{r['id']} помещён на ручную проверку")
          except Exception as e:
              print(f"[deadletter_worker] crashed: {e}")
          # every 10 min, checked AFTER the work: a sleep-first loop never
          # fires at all during a stretch of restarts each under 10 min
          # apart (routine during active deploys) — same fix as cleanup_worker.
          await asyncio.sleep(600)

    @bot.on(events.NewMessage(pattern=r"^/geo$"))
    async def geo_review(event):
        if not event.is_private or event.sender_id != MOD_CHAT:
            return
        import local_geo
        rows = render.board_safe(db.upcoming(limit=600,days=30))
        missing = [e for e in rows if not scheduling.has_ended(e) and
                   (not local_geo.event_point(e) or local_geo.warning(e))]
        lines = [f"<b>Нужно уточнить место · {len(missing)}</b>"]
        for e in missing[:24]:
            label = html.escape(f"#{e['id']} · {e['place'][:60]}")
            link = render._digest_link(e)
            lines.append(f'<a href="{html.escape(link)}">{label}</a>' if link else label)
            if local_geo.warning(e):
                lines.append(local_geo.warning(e))
        await event.reply("\n".join(lines),link_preview=False)

    async def geocoder_worker():
        import local_geo
        while True:
            try:
                count = await asyncio.to_thread(local_geo.refresh)
                if count:
                    print(f"[geocoder] updated {count} places")
            except Exception as exc:
                print("[geocoder]",type(exc).__name__)
            await asyncio.sleep(60)

    async def cleanup_worker():
        """Delete channel posts for events that finished, after a small grace
        period — otherwise the channel/pinboard accumulates every event ever
        posted forever. Checked hourly; each row is only actually due once
        (its end day + CLEANUP_GRACE_DAYS), so an hourly cadence just bounds
        how late a deletion can lag, not how often work happens.

        Deletes via `reader_client` (the userbot / real Telegram user account),
        not `bot` — CONFIRMED live 2026-08-29: Telegram's Bot API hard-refuses
        deleteMessage on anything older than 48h ("Bad Request: message can't
        be deleted"), regardless of admin rights (`can_delete_messages: true`
        confirmed, made no difference). Since CLEANUP_GRACE_DAYS alone is
        already close to that window before this worker even looks at a row,
        every batch was failing 0/100, forever, on a 805-and-growing backlog —
        this wasn't a transient bug, the bot account could never have deleted
        these. A real user account (reader_client) isn't Bot-API-restricted
        this way, so it can delete regardless of age as long as it has rights
        in the channel. Falls back to `bot` if no reader_client was wired in
        (keeps this runnable standalone), though that fallback will hit the
        same 48h wall for anything past it.

        Only ONE batch (Telegram's messages.deleteMessages caps at 100 ids
        per call) per tick, on purpose — draining an 800+ backlog in one go
        risked unknown side effects at that volume; one gentle batch/hour is
        plenty to work through it within a day or two.

        A batch call is all-or-nothing (one bad id fails the whole 100),
        so on failure this falls back to deleting one at a time — slower, but
        it means the deletable ones in a mixed batch still go, instead of a
        single straggler blocking everything behind it.

        Only marks a row archived once its message is CONFIRMED deleted —
        marking it regardless of outcome (the original version of this) means
        a failed delete never gets retried and just sits in the channel
        forever while the DB believes it's gone.

        Runs immediately on start, then hourly — a sleep-first loop would
        never fire at all during a stretch of restarts each under an hour
        apart (routine during active deploys), silently starving this of
        its very first tick.
        """
        deleter = reader_client or bot
        while True:
            try:
                local_today = (datetime.now(timezone.utc) + KLD_OFFSET).date()
                cutoff = (local_today - timedelta(days=CLEANUP_GRACE_DAYS)).strftime("%Y-%m-%d")
                due = db.posted_events_ended_before(cutoff)[:100]
                if due:
                    try:
                        await deleter.delete_messages(
                            PUBLISH_CHANNEL, [int(ev["post_msg_id"]) for ev in due],
                        )
                        for ev in due:
                            db.set_status(ev["id"], "archived")
                        print(f"[cleanup] archived {len(due)} past event post(s)")
                    except Exception:
                        ok = 0
                        for ev in due:
                            try:
                                await deleter.delete_messages(PUBLISH_CHANNEL, [int(ev["post_msg_id"])])
                                db.set_status(ev["id"], "archived")
                                ok += 1
                            except Exception:
                                pass
                            await asyncio.sleep(0.3)
                        print(f"[cleanup] batch failed, per-message fallback: "
                              f"{ok}/{len(due)} archived, rest retry next hour")

                # second sweep: движи (dvizhi) are a SEPARATE table with their
                # own channel_msg_id (organizer-proposed gatherings via /dvizh,
                # or auto-created from an event) — posted_events_ended_before()
                # only ever looked at `events`, so these never got cleaned up
                # at all (found 2026-08-29: 242 published dvizhi rows, zero
                # ever archived, while the events-side cleanup ran clean).
                due_dvizhi = db.dvizhi_ended_before(cutoff)[:100]
                if due_dvizhi:
                    try:
                        await deleter.delete_messages(
                            PUBLISH_CHANNEL, [int(d["channel_msg_id"]) for d in due_dvizhi],
                        )
                        for d in due_dvizhi:
                            db.dvizh_set_status(d["id"], "archived")
                        print(f"[cleanup] archived {len(due_dvizhi)} past dvizh post(s)")
                    except Exception:
                        ok = 0
                        for d in due_dvizhi:
                            try:
                                await deleter.delete_messages(PUBLISH_CHANNEL, [int(d["channel_msg_id"])])
                                db.dvizh_set_status(d["id"], "archived")
                                ok += 1
                            except Exception:
                                pass
                            await asyncio.sleep(0.3)
                        print(f"[cleanup] dvizh batch failed, per-message fallback: "
                              f"{ok}/{len(due_dvizhi)} archived, rest retry next hour")
            except Exception as e:
                print(f"[cleanup_worker] crashed: {e}")
            await asyncio.sleep(3600)

    async def heartbeat_worker():
        """Once a day, report life + queue depth to the mod chat; flags a growing
        dead-letter (LLM outage) so silence never hides a problem."""
        while True:
            await asyncio.sleep(3600)
            local = datetime.now(timezone.utc) + KLD_OFFSET
            # reader liveness: sources post all day, so hours of total silence in
            # the daytime mean the Telethon session or connection is dead
            try:
                last = db.get_meta("last_reader_msg_at")
                if last and 9 <= local.hour < 23:
                    silent_h = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() / 3600
                    if silent_h >= 6 and db.get_meta("reader_silence_alerted") != last:
                        db.set_meta("reader_silence_alerted", last)
                        await bot.send_message(
                            MOD_CHAT,
                            f"🔴 Reader молчит {silent_h:.0f} ч: ни одного поста из источников. "
                            f"Проверь сессию Telegram (journalctl -u kld-events).", link_preview=False)
            except Exception as e:
                print(f"[heartbeat] silence check failed: {e}")
            if local.hour != 10:  # send around 10:00 local
                continue
            day = local.strftime("%Y-%m-%d")
            if db.get_meta("last_heartbeat") == day:
                continue
            db.set_meta("last_heartbeat", day)
            c = db.counts()
            warn = f"\n⚠️ в dead-letter {c['deadletter']} — возможно, LLM лежал" if c["deadletter"] else ""
            try:
                await bot.send_message(
                    MOD_CHAT,
                    f"🟢 Бот жив. Очередь: {c['pending']} на модерации, "
                    f"{c['scheduled']} запланировано, {c['posted']} опубликовано.{warn}",
                    link_preview=False)
            except Exception as e:
                print(f"[heartbeat] failed: {e}")

    async def qa_worker():
        """Periodic second-opinion text-quality pass: re-checks headline/body/
        place against their own source facts for the bugs compose()+
        proofread() have been caught missing in practice — a stray foreign
        word, an invented Russian word, a fabricated/contradicted detail, a
        bare room name missing its venue, a weekday that doesn't match the
        assigned date (real incidents, every one). Each event is checked once
        (qa_checked flag).

        Fixes differ by category since not everything can be fixed the same
        way: language/script/nonsense_word/fabrication go through the normal
        compose() pipeline (it only touches headline+body); place gets a
        deterministic fix from the venue registry, keyed off the SOURCE
        channel (compose() never touches place, and guessing a venue name
        via the LLM would just risk a new fabrication); weekday is flagged
        only — the correct date has to come from re-reading raw_text
        properly, which isn't something to auto-guess. Already-live posts
        get their channel message edited in place. Pending copies go through
        the publication check when selected for sending."""
        import composer
        import venues
        import scheduling
        while True:
            await asyncio.sleep(QA_INTERVAL_HOURS * 3600)
            try:
                cutoff = (datetime.now(timezone.utc)
                          - timedelta(hours=QA_POSTED_LOOKBACK_HOURS)).isoformat()
                rows = db.list_for_qa(cutoff)
                fixed, flagged = [], []
                for ev in rows:
                    # Deterministic, zero-LLM-cost check first — no reason to
                    # spend a verify() call on something a regex already
                    # catches for free (real incident: price='платное...' +
                    # reg_info='свободный вход' fabricated together with
                    # nothing in the source backing either). Runs regardless
                    # of QA_ENABLED — it costs nothing, so there's no token
                    # budget reason to turn it off with the LLM pass.
                    if scheduling.price_reg_info_contradicts(ev):
                        old_reg = ev["reg_info"]
                        db.update_event(ev["id"], reg_info=None)
                        ev = {**ev, "reg_info": None}
                        fixed.append((ev["id"], "price/reg_info contradiction", old_reg, None))
                        if ev.get("status") == "posted" and ev.get("post_msg_id"):
                            try:
                                await bot.edit_message(
                                    PUBLISH_CHANNEL, int(ev["post_msg_id"]),
                                    render.fmt(ev, afisha_links=await _verified_event_board_links()),
                                    link_preview=False)
                            except Exception as e:
                                print(f"[qa] live edit failed for #{ev['id']}: {e}")

                    if not QA_ENABLED:
                        # Leave qa_checked=0 — don't let events silently skip
                        # the LLM pass forever just because it happened to be
                        # off the one time they passed through here; they'll
                        # get picked up once QA_ENABLED is back on.
                        continue

                    facts = composer.facts_for(ev)
                    verdict = await composer.verify(
                        ev["headline"], ev["body"], facts,
                        place=ev.get("place"), date=ev.get("date"))
                    if verdict is None:
                        continue  # LLM unavailable — leave qa_checked=0, retry next tick
                    db.mark_qa_checked(ev["id"])
                    if verdict.ok:
                        continue

                    if verdict.category in ("weekday", "event_facts"):
                        # date-correction needs re-deriving from raw_text, not
                        # a safe thing to auto-guess — surface it instead
                        flagged.append((ev["id"], verdict.issue, ev.get("date")))
                        await asyncio.sleep(0.5)
                        continue

                    if verdict.category == "place":
                        reg = venues.lookup_by_source(ev.get("source"))
                        if not reg or not reg.get("canonical"):
                            flagged.append((ev["id"], verdict.issue, ev.get("place")))
                            await asyncio.sleep(0.5)
                            continue
                        new_place = f"{reg['canonical']}, {ev['place']}"
                        db.update_event(ev["id"], place=new_place)
                        fixed.append((ev["id"], verdict.issue, ev["place"], new_place))
                        if ev.get("status") == "posted" and ev.get("post_msg_id"):
                            ev2 = {**ev, "place": new_place}
                            try:
                                await bot.edit_message(
                                    PUBLISH_CHANNEL, int(ev["post_msg_id"]),
                                    render.fmt(ev2, afisha_links=await _verified_event_board_links()),
                                    link_preview=False)
                            except Exception as e:
                                print(f"[qa] live edit failed for #{ev['id']}: {e}")
                        await asyncio.sleep(0.5)
                        continue

                    new_headline, new_body = await composer.compose(ev)
                    if not new_headline or not new_body:
                        continue
                    db.update_event(ev["id"], headline=new_headline, body=new_body)
                    fixed.append((ev["id"], verdict.issue, ev["headline"], new_headline))
                    if ev.get("status") == "posted" and ev.get("post_msg_id"):
                        ev2 = {**ev, "headline": new_headline, "body": new_body}
                        try:
                            await bot.edit_message(
                                PUBLISH_CHANNEL, int(ev["post_msg_id"]),
                                render.fmt(ev2, afisha_links=await _verified_event_board_links()),
                                link_preview=False)
                        except Exception as e:
                            print(f"[qa] live edit failed for #{ev['id']}: {e}")
                    await asyncio.sleep(0.5)

                if fixed or flagged:
                    lines = []
                    if fixed:
                        lines.append(f"🔍 Автопроверка текста поправила {len(fixed)} пост(ов):")
                        for eid, issue, old, new in fixed:
                            lines.append(
                                f"#{eid}: {html.escape(str(issue or ''))}\n"
                                f"было: {html.escape(str(old or ''))}\n"
                                f"стало: {html.escape(str(new or ''))}"
                            )
                    if flagged:
                        lines.append(f"⚠️ Нашла, но не смогла починить сама ({len(flagged)}) — глянь вручную:")
                        for eid, issue, extra in flagged:
                            lines.append(f"#{eid}: {html.escape(str(issue or ''))} (сейчас: {html.escape(str(extra or ''))})")
                    try:
                        await bot.send_message(MOD_CHAT, "\n\n".join(lines), link_preview=False)
                    except Exception as e:
                        print(f"[qa] mod chat notify failed: {e}")
                    print(f"[qa] fixed {len(fixed)}, flagged {len(flagged)} of {len(rows)} checked")
            except Exception as e:
                print(f"[qa_worker] crashed: {e}")

    # ---- callbacks & commands ---------------------------------------------

    @bot.on(events.CallbackQuery(pattern=rb"(ok|no|ed|sn):(\d+)"))
    async def on_decision(event):
        if not _is_mod_chat(event):
            await event.answer("Нет доступа", alert=True)
            return
        action = event.data_match.group(1).decode()
        row_id = int(event.data_match.group(2))
        ev = db.get(row_id)
        if not ev:
            await event.answer("Событие не найдено", alert=True)
            return

        if action == "no":
            db.set_status(row_id, "rejected")
            db.record_decision(ev, 0)  # learn: you don't want this kind
            await event.edit(f"🗑 Пропущено: {html.escape(ev.get('headline') or ev['title'])}")
            return

        if action == "sn":  # snooze — push the auto-publish deadline a day
            new = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
            db.set_post_at(row_id, new)
            await event.edit(f"📋 {_publication_timing({**ev, 'post_at': new})}\n"
                             f"{html.escape(ev.get('headline') or ev['title'])}")
            return

        if action == "ed":
            _pending_edits[event.sender_id] = row_id
            await event.answer()
            await event.respond(
                "✏️ Пришли новый текст: первая строка — заголовок, "
                "остальное — описание."
            )
            return

        # ok -> publish now. Allow publishing a still-pending OR an already
        # scheduled event (user can override their own scheduling and post
        # immediately); only block if it's already been published.
        if ev["status"] == "posted":
            await event.answer("Уже опубликовано", alert=True)
            return
        # reg_deadline isn't shown anywhere on the card, so a moderator
        # tapping ✅ has no way to notice it's already closed — the automated
        # scheduler checks this (see scheduler_worker above), but a manual
        # publish bypassed it entirely (real incident: two posts went out
        # promoting an application deadline that had already passed).
        import scheduling
        if scheduling.reg_deadline_passed(ev, datetime.now(timezone.utc)):
            await event.answer(
                "Срок подачи заявки уже прошёл (reg_deadline) — публикация "
                "звала бы на то, что уже нельзя сделать. Отредактируй перед "
                "публикацией.", alert=True)
            return
        if db.board_only_source(ev):
            await event.answer("Событие из чата доступно только в афише.", alert=True)
            return
        if await publish(ev, automatic=False):
            db.record_decision(ev, 1)  # learn: you want this kind
            await event.edit(f"✅ Опубликовано (#{ev['id']}): {html.escape(ev.get('headline') or ev['title'])}\n"
                             f"<i>снять: /unpost {ev['id']}</i>")
        else:
            await event.answer("Пост пока не отправлен. Проверь карточку и сообщения бота.", alert=True)

    @bot.on(events.CallbackQuery(pattern=rb"(sc|bk|atc):(\d+)"))
    async def on_sched_menu(event):
        if not _is_mod_chat(event):
            await event.answer("Нет доступа", alert=True)
            return
        action = event.data_match.group(1).decode()
        row_id = int(event.data_match.group(2))
        if not db.get(row_id):
            await event.answer("Событие не найдено", alert=True)
            return
        if action == "sc":
            await event.edit(buttons=_sched_buttons(row_id))
        elif action == "bk":
            await event.edit(buttons=_buttons(row_id))
        elif action == "atc":
            _pending_sched[event.sender_id] = row_id
            await event.answer()
            await event.respond("✍️ Пришли время: «18:00», «10 утра», «6 вечера», "
                                "«завтра 10 утра», «12.07 18:00» или «8 июля 10 утра».")

    @bot.on(events.CallbackQuery(pattern=rb"at:(\d+):([a-z0-9+]+)"))
    async def on_sched_at(event):
        if not _is_mod_chat(event):
            await event.answer("Нет доступа", alert=True)
            return
        row_id = int(event.data_match.group(1))
        ev = db.get(row_id)
        if not ev:
            await event.answer("Событие не найдено", alert=True)
            return
        if db.board_only_source(ev):
            await event.answer("Событие из чата доступно только в афише.", alert=True)
            return
        t = _sched_time(event.data_match.group(2).decode())
        if not t:
            await event.answer("Не понял время", alert=True)
            return
        t = _clamp_post_at(ev, t)
        if not db.schedule_event(row_id, t.isoformat()):
            await event.answer("Событие больше нельзя запланировать.", alert=True)
            return
        await event.edit(f"🕒 {_publication_timing({**ev, 'status': 'scheduled', 'post_at': t.isoformat()})}\n"
                         f"{html.escape(ev.get('headline') or ev['title'])}")

    @bot.on(events.NewMessage(pattern=r"/week"))
    async def on_week(event):
        for _part in _chunks_html(render.digest_text(), limit=4090):
            await event.reply(_part, link_preview=False)

    @bot.on(events.NewMessage(pattern=r"/unpost(?:\s+(\d+))?"))
    async def on_unpost(event):
        """Retract an already-published event: mark rejected, drop it from the
        digest, and try to delete the channel post. Usage: /unpost <id>."""
        if not _is_mod_chat(event):
            return
        arg = event.pattern_match.group(1)
        if not arg:
            await event.reply("Укажи id: <code>/unpost 14</code> "
                              "(id виден в карточке и в /week).")
            return
        row_id = int(arg)
        ev = db.get(row_id)
        if not ev:
            await event.reply(f"Событие #{row_id} не найдено.")
            return
        deleted = False
        dv = db.dvizh_for_event(row_id)
        msg_id = ev.get("post_msg_id") or (dv.get("channel_msg_id") if dv else None)
        if msg_id:
            try:
                await (reader_client or bot).delete_messages(PUBLISH_CHANNEL, int(msg_id))
                deleted = True
            except Exception as e:
                print(f"[moderator] unpost delete failed #{row_id}: {e}")
        if dv:
            db.update_dvizh(dv["id"], status="rejected")
        db.set_status(row_id, "rejected")
        await refresh_digest()
        await refresh_daily_board()
        post_note = "пост удалён из канала" if deleted else "пост в канале удали вручную"
        await event.reply(f"🚫 Снято: {html.escape(ev.get('headline') or ev['title'])}\n"
                          f"Из афиши убрал, {post_note}.")

    @bot.on(events.NewMessage(pattern=r"/pending"))
    async def on_pending(event):
        if not _is_mod_chat(event):
            return
        rows = db.list_pending()
        if not rows:
            await event.reply("Очередь пуста.")
            return
        lines = ["🕓 <b>Очередь</b>"]
        for ev in rows:
            lines.append(f"#{ev['id']} · {html.escape(ev.get('headline') or ev['title'])} · {_publication_timing(ev)}")
        for part in _chunks("\n".join(lines)):
            await event.reply(part, link_preview=False)

    @bot.on(events.NewMessage(pattern=r"/posted"))
    async def on_posted(event):
        """Published upcoming events + their ids, so /unpost has an id to use."""
        if not _is_mod_chat(event):
            return
        rows = [ev for ev in db.upcoming() if ev.get("status") == "posted"]
        if not rows:
            await event.reply("Опубликованных предстоящих событий нет.")
            return
        lines = ["📢 <b>Опубликовано</b> (снять: /unpost &lt;id&gt;)"]
        for ev in rows:
            lines.append(
                f"#{ev['id']} · {render.human_when(ev.get('date'), ev.get('time'))} · "
                f"{html.escape(ev.get('headline') or ev['title'])}"
            )
        for part in _chunks("\n".join(lines)):
            await event.reply(part, link_preview=False)

    @bot.on(events.NewMessage(pattern=r"/status\b"))
    async def on_status(event):
        if not _is_mod_chat(event):
            return
        import covers
        local = datetime.now(timezone.utc) + KLD_OFFSET
        today = local.date().isoformat()
        c = db.counts()
        posted_today = db.count_posted_on_local_day(today, TZ_OFFSET_HOURS)
        daily_subs = len(db.get_users_for_category(_DAILY_DIGEST_CAT))
        with db.closing(db._conn()) as conn:
            cat_subs = conn.execute(
                "SELECT COUNT(DISTINCT user_id) FROM subscriptions WHERE category != ?",
                (_DAILY_DIGEST_CAT,),
            ).fetchone()[0]
            active_rems = conn.execute("SELECT COUNT(*) FROM reminders WHERE sent = 0").fetchone()[0]
        llm_state = "🔴 outage с " + _local(db.get_meta("llm_outage_since")) if db.get_meta("llm_outage_since") else "🟢 OK"
        cover_state = f"🎨 {covers.backend()}" if covers.configured() else "выкл"
        await event.reply(
            f"<b>📊 Статус бота ({local.strftime('%d.%m %H:%M')} KLD)</b>\n\n"
            f"• Очередь: {c['pending']} pending · {c['scheduled']} scheduled · {c['posted']} posted · {c['deadletter']} deadletter\n"
            f"• Сегодня опубликовано: {posted_today}/{DAILY_CAP}\n"
            f"• Последний пост: {_local(db.get_meta('last_post_at'))}\n"
            f"• Последний пост в источниках: {_local(db.get_meta('last_reader_msg_at'))}\n"
            f"• LLM: {llm_state} · Обложки: {cover_state}\n"
            f"• Аудитория в боте: {daily_subs} на утреннюю афишу · {cat_subs} на темы · {active_rems} напоминаний",
            link_preview=False,
        )

    @bot.on(events.NewMessage(pattern=r"/referrals"))
    async def on_referrals(event):
        if str(event.chat_id) != str(MOD_CHAT):
            return  # not for the public — ad/placement performance is your data
        rows = db.referral_counts()
        if not rows:
            await event.reply("Пока ни одного перехода по ref-ссылкам не было.")
            return
        lines = ["📊 <b>Переходы по рекламным ссылкам</b> (t.me/бот?start=ref_&lt;метка&gt;):"]
        for r in rows:
            lines.append(f"  {html.escape(r['tag'])} — {r['hits']} переходов, {r['uniq']} чел.")
        await event.reply("\n".join(lines))

    async def send_public_menu(event) -> None:
        await event.reply(
            "<b>Нишевый Калининград</b> · афиша города\n\n"
            "Напиши своими словами, чего хочется — я подберу события из афиши.\n"
            "Например: <i>«куда сходить завтра вечером с девушкой недорого»</i>, "
            "<i>«что-то творческое на выходных»</i> или просто <i>«вечеринка»</i>.",
            buttons=[
                [Button.inline("📅 Сегодня", b"public_today"), Button.inline("🔥 Выходные", b"public_weekend")],
                [Button.inline("🆓 Бесплатно", b"public_free"), Button.inline("🗓 Неделя", b"public_week")],
                *growth.menu(),
                [Button.inline("Подборки по настроению", b"topics")],
                [Button.inline("✨ Подобрать", b"public_search"), Button.inline("🎲 Случайное", b"public_random")],
                [Button.inline("🔔 Мои темы", b"public_subs"), Button.inline("⏰ Напоминания", b"public_reminders")],
                [Button.inline("☀️ Утром в ЛС", b"daily_settings"), Button.inline("➕ Предложить", b"public_submit")],
            ],
        )

    @bot.on(events.NewMessage(pattern=r"/menu\b"))
    async def on_menu_cmd(event):
        if not event.is_private:
            return
        await send_public_menu(event)

    @bot.on(events.NewMessage(pattern=r"/random\b"))
    async def on_random_cmd(event):
        if not event.is_private:
            return
        await send_random_private(event.sender_id)

    @bot.on(events.NewMessage(pattern=r"/reminders\b"))
    async def on_reminders_cmd(event):
        if not event.is_private:
            return
        await send_reminders_private(event.sender_id)

    def _build_roundup_payload(kind: str):
        local = datetime.now(timezone.utc) + KLD_OFFSET
        now = datetime.now(timezone.utc)
        iso = local.isocalendar()
        week = f"{iso[0]}-W{iso[1]:02d}"
        if kind == "weekend":
            sat, sun = render.weekend_dates(local.date())
            rows = [
                e for e in render.board_safe(db.upcoming(limit=300, days=7, start_date=sat))
                if e.get("date") and e["date"] <= sun and (e.get("date_end") or e["date"]) >= sat
                and not e.get("is_grand") and not config.is_solo_banned(e) and scheduling.has_details(e)
            ]
            recent = ranking.recent_posts()
            rows.sort(key=lambda e: ranking.score(e, now, recent), reverse=True)
            items = editorial.picks([ev for ev in rows if editorial.available(ev, now)], 5)
            text = render.weekend_top_text(items, sat, sun)
            if _visible_len(text) > 1000:
                text = render.weekend_top_text(items, sat, sun, compact=True)
            return f"weekend-{week}", "Куда на выходные в Калининграде", items, text, week
        rows = render.free_roundup_rows(now)
        items = rows[:5]
        text = render.free_roundup_text(rows)
        return f"free-{week}", "Бесплатные события недели в Калининграде", items, text, week

    async def _send_roundup_preview(event, kind: str, *, force: bool = False) -> None:
        slug, theme, items, text, _ = _build_roundup_payload(kind)
        if not items:
            await event.reply("Пока недостаточно событий для этой подборки.")
            return
        label = "«Выходные»" if kind == "weekend" else "«Бесплатно»"
        if AUTO_COVERS:
            await event.reply(f"🎨 Собираю альбом из {len(items)} карточек…")
            await _send_roundup_with_cover(slug, theme, items, text, target=MOD_CHAT, force=force)
            await bot.send_message(
                MOD_CHAT,
                f"👁 <b>Превью альбома {label} готово</b> (в канал не ушло). Выпускаем?",
                buttons=[[
                    Button.inline("📢 Выпустить в канал", f"pub_roundup:{kind}".encode()),
                    Button.inline("🔄 Перерисовать", f"regen_roundup:{kind}".encode()),
                ]],
            )
            return
        await event.reply(
            f"👁 <b>Превью подборки {label}</b> (в канал не ушло)\n\n{text}",
            link_preview=False,
            buttons=[[Button.inline("📢 Выпустить в канал", f"pub_roundup:{kind}".encode())]],
        )

    @bot.on(events.NewMessage(pattern=r"/preview_(weekend|free)\b"))
    async def on_preview_roundup(event):
        if not _is_mod_chat(event):
            return
        await _send_roundup_preview(event, event.pattern_match.group(1), force=False)

    @bot.on(events.CallbackQuery(pattern=rb"regen_roundup:(weekend|free)$"))
    async def on_regen_roundup(event):
        if not _is_mod_chat(event):
            await event.answer("Нет доступа", alert=True)
            return
        kind = event.pattern_match.group(1).decode()
        await event.answer("Перерисовываю карточки…")
        await _send_roundup_preview(event, kind, force=True)

    @bot.on(events.CallbackQuery(pattern=rb"pub_roundup:(weekend|free)$"))
    async def on_publish_roundup(event):
        if not _is_mod_chat(event):
            await event.answer("Нет доступа", alert=True)
            return
        kind = event.pattern_match.group(1).decode()
        slug, theme, items, text, week = _build_roundup_payload(kind)
        if not items:
            await event.answer("Подборка пуста", alert=True)
            return
        await event.answer("Публикую альбом в канал…")
        await _send_roundup_with_cover(slug, theme, items, text)
        db.set_meta("last_weekend_top" if kind == "weekend" else "last_free_roundup", week)
        db.set_meta("last_post_at", datetime.now(timezone.utc).isoformat())
        await event.edit("✅ Альбом подборки опубликован в канал!", buttons=None)

    @bot.on(events.NewMessage(pattern=r"/ask(?:\s+([\s\S]+))?$"))
    async def on_ask_cmd(event):
        if not event.is_private:
            return
        query = (event.pattern_match.group(1) or "").strip()
        if not query:
            _pending_search.add(event.sender_id)
            await event.reply(
                "✨ Напиши свой запрос следующим сообщением — например:\n"
                "<i>«куда сходить завтра вечером с девушкой недорого»</i>"
            )
            return
        await send_search_private(event, query)

    @bot.on(events.NewMessage(pattern=r"/(?:help|start)(?:\s+(\S+))?"))
    async def on_help(event):
        # deep-link from the schedule: /start card_<id> → re-send that post's card
        payload = event.pattern_match.group(1)
        if payload and payload.startswith("card_") and event.is_private and event.sender_id == MOD_CHAT:
            try:
                rid = int(payload[5:])
            except ValueError:
                rid = 0
            ev = db.get(rid) if rid else None
            if ev:
                await send_card(ev)
            else:
                await event.reply("Не нашёл этот пост — возможно, уже опубликован или снят.")
            return
        # ad/cross-promo deep-link: t.me/<bot>?start=ref_<tag> — a stranger, not
        # you, is on the other end of this one. Log the hit (Telegram gives no
        # join-source data for a plain channel link, so this is the only way to
        # measure a placement) and point them at the channel — never show the
        # internal moderation help text to the public.
        if payload and payload.startswith("ref_"):
            if event.is_private and event.sender_id != MOD_CHAT:
                channel_metrics.track("start", "ref")
            tag = payload[4:][:64]
            if not event.is_private:
                return
            if event.sender_id != MOD_CHAT:
                db.add_referral(tag, event.sender_id)
            promo = re.fullmatch(r"threads_(\d{8})_[123]", tag)
            if promo:
                day = promo[1][:4]+"-"+promo[1][4:6]+"-"+promo[1][6:]
                await send_today_private(event.sender_id, day if day in render.digest_days() else None)
                return
            await event.reply(
                "👋 Привет! Это бот канала «Нишевый Калининград».\n\n"
                "Мы собираем локальные тусовки без гранд-концертов и звёзд — "
                "настолки, шахматы, языковые клубы, квартирники, лекции и "
                "вылазки. Загляни в канал:\n"
                f"{CHANNEL_URL}"
            )
            return
        if not event.is_private:
            return
        if event.sender_id != MOD_CHAT and getattr(event, "raw_text", "").startswith("/start"):
            channel_metrics.track("start", payload if payload in ("today", "week", "free", "daily") else "other")
        if payload and re.fullmatch(r"event_[0-9]{1,10}",payload):
            item = db.get(int(payload[6:]))
            if (not item or item["status"] not in growth.LIVE or scheduling.has_ended(item)
                    or not render.board_safe([item]) or not item.get("place") or not item.get("date")):
                await event.reply("Событие больше недоступно. Вот афиша на сегодня.")
                await send_today_private(event.sender_id)
                return
            buttons = _event_action_buttons([item], event.sender_id)
            await event.reply(render.fmt(item),buttons=buttons,link_preview=False)
            return
        if payload and payload.startswith("day_"):
            try:
                day = datetime.strptime(payload[4:], "%Y%m%d").date().isoformat()
            except ValueError:
                day = ""
            if day not in render.digest_days():
                await event.reply("Эта дата вне текущей недели. Вот афиша на сегодня.")
                day = render.digest_days()[0]
            await send_today_private(event.sender_id, day)
            return
        if payload == "today":
            await send_today_private(event.sender_id)
            return
        if payload == "week":
            await send_week_private(event.sender_id)
            return
        if payload == "weekend":
            await send_weekend_private(event.sender_id)
            return
        if payload == "free":
            await send_free_private(event.sender_id)
            return
        if payload == "submit":
            _pending_ugc.add(event.sender_id)
            await event.reply("➕ Пришли текст (и фото, если есть) анонса — я передам его модераторам.")
            return
        if event.sender_id != MOD_CHAT or payload in ("daily", "menu"):
            if payload == "daily":
                subscribed = _DAILY_DIGEST_CAT in db.get_user_subs(event.sender_id)
                label = "Отписаться" if subscribed else "Получать утром"
                await event.reply(
                    "Утренняя афиша Калининграда",
                    buttons=[[Button.inline(label, b"daily_confirm")]],
                )
            else:
                await send_public_menu(event)
            return
        await event.reply(
            "<b>Калининградский движ — бот</b>\n\n"
            "Я показываю каждое найденное событие карточкой с кнопками:\n"
            "✅ Сейчас — опубликовать немедленно\n"
            "✏️ Править — заменить текст\n"
            "🕒 Отложить — выбрать время публикации (пресеты или своё)\n"
            "🗑 Пропустить — не публиковать\n\n"
            "Бот выбирает автопосты из кандидатов по рейтингу и доступному времени.\n\n"
            "💬 Или просто напиши мне словами, что сделать:\n"
            "«отложи Купалу на завтра 18:00», «опубликуй Пьеху сейчас», "
            "«сними велодень», «покажи очередь» — пойму и переспрошу перед действием.\n\n"
            "Команды:\n"
            "/status — пульс бота (очередь, лимиты, LLM, подписчики)\n"
            "/menu — открыть пользовательское меню\n"
            "/ask &lt;запрос&gt; — протестировать ИИ-подбор событий\n"
            "/preview_weekend / /preview_free — превью подборок (только тебе)\n"
            "/pending — что в очереди\n"
            "/posted — опубликованное (с id для /unpost)\n"
            "/week — афиша недели\n"
            "/cover &lt;id&gt; — сгенерировать обложку события\n"
            "/unpost &lt;id&gt; — снять опубликованное (убрать из афиши + удалить пост)\n"
            "/dvizh &lt;текст&gt; — предложить свой сбор (что, когда, где)\n"
            "/referrals — переходы по рекламным ссылкам (t.me/бот?start=ref_&lt;метка&gt;)"
        )

    # FEATURE 4: PREMIUM PINS
    generating_covers: set[int] = set()

    @bot.on(events.NewMessage(pattern=r"^/cover\s+(\d+)\s*$"))
    async def on_cover(event):
        if not event.is_private or event.sender_id != MOD_CHAT:
            return
        import covers
        if not covers.configured():
            await event.reply("Добавь GEMINI_API_KEY или OPENAI_API_KEY в .env на сервере.")
            return
        row_id = int(event.pattern_match.group(1))
        ev = db.get(row_id)
        if not ev or ev["status"] not in ("pending", "scheduled"):
            await event.reply("Это событие уже вне очереди.")
            return
        if ev.get("media_path") or row_id in generating_covers:
            await event.reply("Картинка уже есть или генерируется.")
            return
        generating_covers.add(row_id)
        try:
            path = covers.preview_path(row_id)
            if not path.is_file():
                await event.reply("Генерирую обложку…")
                path = await covers.generate(row_id, ev)
            await bot.send_file(
                MOD_CHAT, str(path), caption=f"Иллюстрация для события #{row_id}",
                buttons=[[Button.inline("Прикрепить", f"cover_attach:{row_id}".encode())]],
            )
        except Exception as exc:
            print(f"[covers] #{row_id}: {type(exc).__name__}")
            await event.reply("Картинка не получилась. Карточка события доступна в очереди.")
        finally:
            generating_covers.discard(row_id)

    @bot.on(events.CallbackQuery(pattern=rb"^cover_attach:(\d+)$"))
    async def on_attach_cover(event):
        if not event.is_private or event.sender_id != MOD_CHAT:
            return
        import covers
        row_id = int(event.pattern_match.group(1))
        path = covers.preview_path(row_id)
        if path.is_file() and db.attach_generated_cover(row_id, str(path)):
            await event.edit(f"Иллюстрация прикреплена к событию #{row_id}.", buttons=None)
            await event.answer()
        else:
            await event.answer("Событие уже обработано или у него есть картинка.", alert=True)

    @bot.on(events.NewMessage(pattern=r"/premium(?:\s+(\d+))?"))
    async def on_premium(event):
        if not _is_mod_chat(event):
            return
        arg = event.pattern_match.group(1)
        if not arg:
            await event.reply("Укажи id: <code>/premium 14</code>")
            return
        row_id = int(arg)
        ev = db.get(row_id)
        if not ev:
            await event.reply(f"Событие #{row_id} не найдено.")
            return
        new_state = db.toggle_premium(row_id)
        state_str = "включен ✅ (красный пин)" if new_state else "выключен ❌"
        await event.reply(f"Премиум статус для #{row_id} ({html.escape(ev.get('title') or '')}) {state_str}")

    # FEATURE 3: TAG SUBSCRIPTIONS — must use the exact category names from
    # normalizer.CATEGORIES so publish()'s db.get_users_for_category(cat) matches.
    from normalizer import CATEGORIES as _ALL_CATEGORIES
    SUB_CATEGORIES = [c for c in _ALL_CATEGORIES if c != "другое"]

    def _sub_buttons(my_subs: list) -> list:
        buttons = []
        row = []
        for c in SUB_CATEGORIES:
            mark = "✅ " if c in my_subs else "❌ "
            row.append(Button.inline(f"{mark}{c}", f"sub_toggle:{c}".encode("utf-8")))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        return buttons

    @bot.on(events.NewMessage(pattern=r"/subs"))
    async def on_subs(event):
        # We handle this even in PM from regular users
        if not event.is_private:
            await event.reply("Настройки подписок работают только в личных сообщениях с ботом.")
            return

        my_subs = db.get_user_subs(event.sender_id)
        await event.reply("Управление подписками на категории событий. Выберите интересные темы, "
                          "и бот пришлет уведомление сразу после публикации события!",
                          buttons=_sub_buttons(my_subs))

    @bot.on(events.CallbackQuery(pattern=rb"sub_toggle:(.+)"))
    async def on_sub_toggle(event):
        cat = event.data_match.group(1).decode("utf-8")
        if cat not in SUB_CATEGORIES:
            await event.answer("Неизвестная категория", alert=True)
            return
        db.toggle_subscription(event.sender_id, cat)

        my_subs = db.get_user_subs(event.sender_id)
        await event.edit("Управление подписками на категории событий. Выберите интересные темы, "
                         "и бот пришлет уведомление сразу после публикации события!",
                         buttons=_sub_buttons(my_subs))

    # FEATURE 4: DAILY DIGEST BY DM — subscribe via the button on the "Афиша
    # дня" board post, or /daily in PM; the bot sends the same board text
    # straight to your DMs each morning, so channel notifications can be
    # muted without missing the day's lineup. Reuses the subscriptions table
    # with a sentinel category, since it's the same "which user wants what"
    # shape as the tag subscriptions above.
    _DAILY_DIGEST_CAT = "_daily_digest"
    _DAILY_SUB_MSG = ("Готово ✅ Каждое утро буду присылать сюда афишу дня. "
                       "Уведомления канала можно спокойно отключить — здесь не пропустишь. "
                       "Отписаться — снова нажми кнопку под афишей или напиши /daily.")

    def _event_action_buttons(rows: list[dict], user_id: int, limit: int = 5) -> list:
        """Compact per-event buttons: 2h reminder toggle + .ics calendar export."""
        active_rems = db.user_reminders(user_id)
        buttons = []
        now = datetime.now(timezone.utc)
        for ev in rows[:limit]:
            eid = ev["id"]
            if not ev.get("date"):
                continue
            short = (ev.get("headline") or ev.get("title") or "Событие")[:22]
            rem_label = f"✅ {short}" if eid in active_rems else f"⏰ {short}"
            start = scheduling._start_utc(ev) if ev.get("time") else None
            calendar = Button.inline(f"📅 {short}", f"ics:{eid}".encode())
            if eid in active_rems or (start and start - now > timedelta(minutes=30)):
                buttons.append([Button.inline(rem_label, f"rem:{eid}".encode()),
                                Button.inline("📅 .ics", f"ics:{eid}".encode())])
            else:
                buttons.append([calendar])
            buttons[-1].append(Button.inline("Хочу пойти", f"want:{eid}".encode()))
        return buttons

    async def send_today_private(user_id: int, day: str | None = None) -> None:
        today = day or (datetime.now(timezone.utc) + KLD_OFFSET).date().isoformat()
        rows = render.day_rows(today, datetime.now(timezone.utc))
        favs = [c for c in db.get_user_subs(user_id) if not c.startswith("_")]
        text = render.daily_board_text(rows, today, favorite_categories=favs or None)
        chunks = _chunks_html(text, limit=4090)
        for i, chunk in enumerate(chunks):
            btns = _event_action_buttons(rows, user_id) if (i == len(chunks) - 1 and rows) else None
            await bot.send_message(user_id, chunk, link_preview=False, buttons=btns)

    async def send_week_private(user_id: int) -> None:
        for chunk in _chunks_html(render.digest_text(), limit=4090):
            await bot.send_message(user_id, chunk, link_preview=False)

    async def send_weekend_private(user_id: int) -> None:
        local = datetime.now(timezone.utc) + KLD_OFFSET
        sat, sun = render.weekend_dates(local.date())
        rows = [
            e for e in render.board_safe(db.upcoming(limit=300, days=1, start_date=sat))
            if e.get("date") and e["date"] <= sun and (e.get("date_end") or e["date"]) >= sat
        ]
        recent = ranking.recent_posts()
        now = datetime.now(timezone.utc)
        rows.sort(key=lambda e: ranking.score(e, now, recent), reverse=True)
        rows = editorial.picks([ev for ev in rows if editorial.available(ev, now)], 5)
        text = render.weekend_top_text(rows, sat, sun)
        chunks = _chunks_html(text, limit=4090)
        for i, chunk in enumerate(chunks):
            btns = _event_action_buttons(rows[:5], user_id) if (i == len(chunks) - 1 and rows) else None
            await bot.send_message(user_id, chunk, link_preview=False, buttons=btns)

    async def send_free_private(user_id: int) -> None:
        rows = render.free_roundup_rows(datetime.now(timezone.utc), include_grand=True)
        text = render.free_roundup_text(rows)
        chunks = _chunks_html(text, limit=4090)
        for i, chunk in enumerate(chunks):
            btns = _event_action_buttons(rows[:5], user_id) if (i == len(chunks) - 1 and rows) else None
            await bot.send_message(user_id, chunk, link_preview=False, buttons=btns)

    async def send_search_private(event, query: str) -> None:
        import concierge
        async with bot.action(event.chat_id, "typing"):
            res = await concierge.recommend(query, event.sender_id)
        if not res.items:
            if event.sender_id != MOD_CHAT:
                channel_metrics.search_miss(query)
            msg = html.escape(res.reply) if res.reply else (
                f"По запросу «{html.escape(query[:60])}» ничего подходящего не нашёл."
            )
            await event.reply(
                f"{msg}\n\nПопробуй сформулировать иначе или предложи своё событие в канал:",
                buttons=[[Button.inline("➕ Предложить событие", b"public_submit")]],
            )
            return
        lines = []
        if res.reply:
            lines.extend((f"✨ {html.escape(res.reply)}", ""))
        else:
            lines.extend((f"🔍 <b>Нашёл по «{html.escape(query[:60])}»</b>:", ""))
        rows = [ev for ev, _ in res.items]
        for idx, (ev, why) in enumerate(res.items, 1):
            emoji = render.CATEGORY_EMOJI.get(ev.get("category"), "📌")
            when = render.human_range(ev.get("date"), ev.get("date_end"), ev.get("time"))
            title = html.escape(ev.get("headline") or ev.get("title") or "Событие")
            link = render._digest_link(ev)
            if link:
                title = f'<a href="{html.escape(link)}">{title}</a>'
            meta = [html.escape(when)]
            if ev.get("place"):
                meta.append(f'<a href="{html.escape(render.maps_link(ev["place"]))}">{html.escape(ev["place"])}</a>')
            if ev.get("price"):
                meta.append(html.escape(ev["price"]))
            lines.append(f"{idx}. {emoji} <b>{title}</b>")
            lines.append(f"   {' · '.join(meta)}")
            if why:
                lines.append(f"   <i>{html.escape(why)}</i>")
            lines.append("")
        await event.reply(
            "\n".join(lines).rstrip(),
            link_preview=False,
            buttons=_event_action_buttons(rows, event.sender_id),
        )

    @bot.on(events.NewMessage(pattern=r"/submit"))
    async def on_submit_cmd(event):
        if not event.is_private:
            return
        _pending_ugc.add(event.sender_id)
        await event.reply("➕ Пришли текст (и фото, если есть) анонса — я передам его модераторам.")

    async def send_random_private(user_id: int, *, exclude_id: int | None = None) -> None:
        import random
        import urllib.parse
        today_iso = (datetime.now(timezone.utc) + KLD_OFFSET).date().isoformat()
        now = datetime.now(timezone.utc)
        rows = [
            e for e in render.board_safe(db.upcoming(limit=200, days=7, start_date=today_iso))
            if not e.get("is_grand") and not config.is_solo_banned(e) and scheduling.has_details(e)
            and not scheduling.has_ended(e, now) and not scheduling.reg_deadline_passed(e, now)
        ]
        if not rows:
            await bot.send_message(user_id, "Пока нет событий на ближайшую неделю — загляни попозже.")
            return
        recent = ranking.recent_posts()
        rows.sort(key=lambda e: ranking.score(e, now, recent), reverse=True)
        pool = [e for e in rows[:12] if e["id"] != exclude_id] or rows[:12]
        ev = random.choice(pool)
        emoji = render.CATEGORY_EMOJI.get(ev.get("category"), "📌")
        title = html.escape(ev.get("headline") or ev.get("title") or "Событие")
        when = html.escape(render.human_range(ev.get("date"), ev.get("date_end"), ev.get("time")))
        lines = ["🎲 <b>Идея, куда сходить</b>", "", f"{emoji} <b>{title}</b>", f"🗓 {when}"]
        if ev.get("place"):
            lines.append(f'📍 <a href="{html.escape(render.maps_link(ev["place"]))}">{html.escape(ev["place"])}</a>')
        if ev.get("price"):
            lines.append(f"💰 {html.escape(ev['price'])}")
        summary = (ev.get("body") or ev.get("summary") or "").strip()
        if summary:
            lines.extend(("", html.escape(summary[:320])))
        link = render._digest_link(ev)
        if link:
            lines.append(f'\n🔗 <a href="{html.escape(link)}">подробнее</a>')
        rem_label = "✅ Напоминание стоит" if ev["id"] in db.user_reminders(user_id) else "⏰ Напомнить за 2ч"
        row1 = [Button.inline(rem_label, f"rem:{ev['id']}".encode()), Button.inline("📅 .ics", f"ics:{ev['id']}".encode())]
        row2 = [Button.inline("🎲 Ещё вариант", f"rnd:{ev['id']}".encode())]
        if link:
            share_text = f"Пойдём сюда? {ev.get('headline') or ev.get('title') or ''}"
            share_url = f"https://t.me/share/url?url={urllib.parse.quote(link)}&text={urllib.parse.quote(share_text)}"
            row2.append(Button.url("📤 Позвать друга", share_url))
        await bot.send_message(user_id, "\n".join(lines), link_preview=False, buttons=[row1, row2])

    async def send_reminders_private(user_id: int) -> None:
        rows = db.user_reminders_detailed(user_id)
        if not rows:
            await bot.send_message(
                user_id,
                "⏰ У тебя пока нет активных напоминаний.\n"
                "Нажми кнопку ⏰ под любым событием в поиске, афише дня или «Выходных» — и я напомню за 2 часа до начала.",
            )
            return
        lines = ["⏰ <b>Твои напоминания</b>", ""]
        buttons = []
        for r in rows:
            title = html.escape(r.get("headline") or r.get("title") or "Событие")
            when = html.escape(render.human_range(r.get("date"), r.get("date_end"), r.get("time")))
            lines.append(f"• <b>{title}</b>\n  событие: {when} · пинг: {_local(r['remind_at'])}")
            short = (r.get("headline") or r.get("title") or "Событие")[:24]
            buttons.append([Button.inline(f"❌ Отменить: {short}", f"rem_del:{r['event_id']}".encode())])
        await bot.send_message(user_id, "\n".join(lines), link_preview=False, buttons=buttons[:10])

    @bot.on(events.CallbackQuery(pattern=rb"rnd:(\d+)$"))
    async def on_random_next(event):
        if not event.is_private:
            return
        await event.answer()
        await send_random_private(event.sender_id, exclude_id=int(event.pattern_match.group(1)))

    @bot.on(events.CallbackQuery(pattern=rb"rem_del:(\d+)$"))
    async def on_reminder_delete(event):
        if not event.is_private:
            return
        eid = int(event.pattern_match.group(1))
        db.remove_reminder(event.sender_id, eid)
        await event.answer("Напоминание отменено.")
        await send_reminders_private(event.sender_id)

    @bot.on(events.CallbackQuery(pattern=rb"public_(today|week|weekend|free|search|subs|submit|random|reminders)$"))
    async def on_public_board(event):
        if not event.is_private:
            return
        await event.answer()
        kind = event.pattern_match.group(1)
        if kind == b"today":
            await send_today_private(event.sender_id)
        elif kind == b"week":
            await send_week_private(event.sender_id)
        elif kind == b"weekend":
            await send_weekend_private(event.sender_id)
        elif kind == b"free":
            await send_free_private(event.sender_id)
        elif kind == b"random":
            await send_random_private(event.sender_id)
        elif kind == b"reminders":
            await send_reminders_private(event.sender_id)
        elif kind == b"search":
            _pending_search.add(event.sender_id)
            await event.respond(
                "✨ Напиши, что ищешь — можно прямо своими словами:\n"
                "• <i>«куда сходить завтра вечером с девушкой недорого»</i>\n"
                "• <i>«что-то творческое на выходных»</i>\n"
                "• <i>«бесплатно сегодня в центре»</i>\n"
                "• или просто ключевое слово: <i>джаз</i>, <i>шахматы</i>, <i>Зеленоградск</i>."
            )
        elif kind == b"subs":
            my_subs = db.get_user_subs(event.sender_id)
            await event.respond(
                "Управление подписками на категории событий. Выберите интересные темы — "
                "бот пришлёт уведомление о новых постах и выделит их в утренней афише:",
                buttons=_sub_buttons(my_subs),
            )
        elif kind == b"submit":
            _pending_ugc.add(event.sender_id)
            await event.respond("➕ Пришли текст (и фото, если есть) анонса — я передам его модераторам.")

    @bot.on(events.CallbackQuery(pattern=rb"rem:(\d+)$"))
    async def on_reminder_toggle(event):
        if not event.is_private:
            return
        eid = int(event.pattern_match.group(1))
        ev = db.get(eid)
        if not ev or ev.get("status") not in ("pending", "scheduled", "posted") or not render.board_safe([ev]):
            await event.answer("Событие не найдено", alert=True)
            return
        if eid in db.user_reminders(event.sender_id):
            db.remove_reminder(event.sender_id, eid)
            await event.answer("Напоминание отменено.")
            return
        start = scheduling._start_utc(ev)
        now = datetime.now(timezone.utc)
        if not ev.get("time") or not start or start <= now:
            await event.answer("Событие уже началось или в анонсе нет точного времени.", alert=True)
            return
        remind_at = start - timedelta(hours=2)
        if remind_at <= now:
            remind_at = start - timedelta(minutes=30)
        if remind_at <= now:
            await event.answer("До начала меньше получаса — самое время выходить!", alert=True)
            return
        db.add_reminder(event.sender_id, eid, remind_at.isoformat())
        await event.answer(f"⏰ Напомню {_local(remind_at.isoformat())}!", alert=True)

    @bot.on(events.CallbackQuery(pattern=rb"ics:(\d+)$"))
    async def on_ics_export(event):
        if not event.is_private:
            return
        eid = int(event.pattern_match.group(1))
        ev = db.get(eid)
        if (not ev or not ev.get("date") or ev.get("status") not in ("pending", "scheduled", "posted")
                or not render.board_safe([ev])):
            await event.answer("Событие недоступно для добавления в календарь.", alert=True)
            return
        from io import BytesIO
        await event.answer("Готовлю файл календаря…")
        buf = BytesIO(render.build_ics(ev))
        buf.name = f"event_{eid}.ics"
        await bot.send_file(
            event.sender_id, buf,
            caption=f"📅 {html.escape(ev.get('headline') or ev.get('title') or 'Событие')} — открой файл, чтобы добавить в календарь.",
        )

    @bot.on(events.CallbackQuery(pattern=rb"daily_(settings|confirm)$"))
    async def on_daily_settings(event):
        if not event.is_private:
            return
        await event.answer()
        if event.pattern_match.group(1) == b"settings":
            subscribed = _DAILY_DIGEST_CAT in db.get_user_subs(event.sender_id)
            label = "Отписаться" if subscribed else "Получать утром"
            await event.respond("Утренняя афиша Калининграда",
                                buttons=[[Button.inline(label, b"daily_confirm")]])
            return
        now_on = db.toggle_subscription(event.sender_id, _DAILY_DIGEST_CAT)
        await event.edit(_DAILY_SUB_MSG if now_on else "Утренняя подписка отключена.", buttons=None)
        if now_on:
            await send_today_private(event.sender_id)

    @bot.on(events.CallbackQuery(pattern=rb"daily_sub$"))
    async def on_daily_sub_toggle(event):
        now_on = db.toggle_subscription(event.sender_id, _DAILY_DIGEST_CAT)
        if not now_on:
            await event.answer("Отписал от утренней афиши.")
            return
        try:
            await bot.send_message(event.sender_id, _DAILY_SUB_MSG)
            await event.answer("Подписал! Проверь личные сообщения от бота 👆")
        except Exception:
            # Telegram won't let a bot message someone who never started a
            # chat with it — a tap on a CHANNEL post's button doesn't count
            # as that. Undo the subscription rather than leave them opted in
            # to something that can never actually be delivered.
            db.toggle_subscription(event.sender_id, _DAILY_DIGEST_CAT)
            await event.answer(
                "Сначала напиши боту в личку хотя бы «Привет» — ссылка на бота есть "
                "в описании канала (Telegram не даёт ботам писать первыми). "
                "Потом нажми кнопку ещё раз.", alert=True)

    @bot.on(events.NewMessage(pattern=r"/daily"))
    async def on_daily(event):
        if not event.is_private:
            await event.reply("Эта команда работает только в личных сообщениях с ботом.")
            return
        now_on = db.toggle_subscription(event.sender_id, _DAILY_DIGEST_CAT)
        if now_on:
            await event.reply(_DAILY_SUB_MSG)
        else:
            await event.reply("Отписал от утренней афиши. Вернуть — снова /daily")

    @bot.on(events.NewMessage)
    async def on_edit_text(event):
        """Capture free-typed input after Edit or custom-schedule button press."""
        if event.out or event.raw_text.startswith("/"):
            return
        # custom schedule time?
        sid = _pending_sched.pop(event.sender_id, None)
        if sid is not None:
            t = _parse_when(event.raw_text)
            if not t:
                _pending_sched[event.sender_id] = sid  # keep waiting
                await event.reply("Не понял время. Пример: «18:00», «10 утра», "
                                  "«завтра 10 утра», «12.07 18:00», «8 июля 10 утра».")
                return
            ev = db.get(sid)
            if not ev:
                await event.reply("Событие не найдено.")
                return
            if db.board_only_source(ev):
                await event.reply("Событие из чата доступно только в афише.")
                return
            t = _clamp_post_at(ev, t)
            if not db.schedule_event(sid, t.isoformat()):
                await event.reply("Событие больше нельзя запланировать.")
                return
            ev = db.get(sid)
            await event.reply(f"🕒 {_publication_timing(ev)}\n{html.escape(ev.get('headline') or ev['title'])}")
            return
        row_id = _pending_edits.pop(event.sender_id, None)
        if row_id is None:
            if event.is_private and event.sender_id in _pending_search and event.raw_text.strip():
                _pending_search.discard(event.sender_id)
                await send_search_private(event, event.raw_text.strip())
                return
            # not mid-edit/schedule: treat as a free-text request to the AI
            # assistant, but only inside the mod chat (never in the community chat)
            if _is_mod_chat(event) and event.raw_text.strip():
                await _assist(event)
            elif event.is_private and not _is_mod_chat(event):
                if event.sender_id in _pending_ugc or getattr(event.message, "photo", None):
                    _pending_ugc.discard(event.sender_id)
                    await _handle_ugc(event)
                elif event.raw_text.strip():
                    await send_search_private(event, event.raw_text.strip())
            return
        parts = event.raw_text.split("\n", 1)
        db.update_text(row_id, parts[0].strip(),
                       parts[1].strip() if len(parts) > 1 else "")
        await event.reply("Обновил. Вот новый вариант:")
        await send_card(db.get(row_id))
        return

    # ---- AI assistant: free text in the mod chat -> confirmed action --------

    def _is_mod_chat(event) -> bool:
        try:
            return int(event.chat_id) == int(MOD_CHAT)
        except (TypeError, ValueError):
            return str(event.chat_id) == str(MOD_CHAT)

    _botname = {"u": None}

    async def _bot_username() -> str | None:
        if _botname["u"] is None:
            try:
                me = await bot.get_me()
                if me and me.username:
                    db.set_meta("public_bot_username", me.username)
                    _botname["u"] = me.username
            except Exception:
                return None
        return _botname["u"] or None

    async def _handle_ugc(event):
        text = event.message.text or ""
        if not text and not getattr(event.message, 'photo', None):
            return
        
        await event.reply("Спасибо! Я передал анонс модераторам на проверку. Если всё ок, скоро он появится в канале и на карте!")
        
        from normalizer import normalize_all_chunked
        try:
            uname = getattr(event.sender, 'username', None)
            bio = f"От пользователя @{uname}" if uname else f"От пользователя {event.sender_id}"
            local_today = (datetime.now(timezone.utc) + KLD_OFFSET).date()
            events_list = await normalize_all_chunked(text, "Предложка", local_today, source_bio=bio)
        except Exception as e:
            print(f"[ugc] normalize failed: {e}")
            events_list = []
            
        if events_list:
            for ev_dict in events_list:
                ev_dict["source_url"] = f"tg://user?id={event.sender_id}"
                rid = db.insert_pending(ev_dict)
                if rid > 0:
                    await pending_queue.put(rid)
        else:
            await bot.forward_messages(MOD_CHAT, event.message)
            await bot.send_message(MOD_CHAT, "☝️ Пришло в предложку (не распознано ИИ как событие, проверьте вручную).", link_preview=False)

    async def _review_link(ev: dict) -> str | None:
        """Where to jump to double-check a post: the live channel post if already
        published, else a deep-link that makes the bot re-send its card (preview)."""
        if ev.get("status") == "posted" and ev.get("post_msg_id"):
            return render._channel_post_url(ev["post_msg_id"])
        un = await _bot_username()
        return f"https://t.me/{un}?start=card_{ev['id']}" if un else None

    async def _linked(ev: dict, text: str) -> str:
        link = await _review_link(ev)
        safe = html.escape(text)
        return f'<a href="{html.escape(link)}">{safe}</a>' if link else safe

    async def _run_intent(it) -> str:
        """Execute a confirmed Intent; return a status line for the user."""
        a = it.action
        if a == "show_scheduled":
            rows = [e for e in db.list_active(200)
                    if (e.get("post_at") and e["status"] == "scheduled")
                    or _publication_timing(e) == "Кандидат на автопубликацию"]
            if not rows:
                return "Расписание пусто."
            rows.sort(key=lambda e: (e["status"] != "scheduled", e.get("post_at") or ""))
            out = ["🗓 <b>Назначенные посты и кандидаты</b>"]
            for e in rows:
                title = await _linked(e, e.get('headline') or e['title'])
                out.append(
                    f"#{e['id']} · {_publication_timing(e)} · "
                    f"событие {render.human_range(e.get('date'), e.get('date_end'), e.get('time'))} · "
                    f"{title}")
            return "\n".join(out)

        if a in ("show_pending", "show_posted"):
            if a == "show_posted":
                rows = [e for e in db.list_active(120) if e["status"] == "posted"]
            else:  # pending WITHOUT a slot = truly waiting for your ✅
                rows = [e for e in db.list_active(120)
                        if e["status"] == "pending" and not e.get("post_at")]
            if not rows:
                return "Пусто."
            out = []
            for e in rows:
                title = await _linked(e, e.get('headline') or e['title'])
                out.append(f"#{e['id']} · {render.human_range(e.get('date'), e.get('date_end'), e.get('time'))} · "
                           f"{title}")
            return "\n".join(out)

        if a == "search_events":
            query = (it.query or "").lower()
            if not query:
                return "Нет запроса для поиска."
            results = []
            for e in db.list_active(200):
                text_to_search = f"{e.get('title','')} {e.get('headline','')} {e.get('body','')} {e.get('summary','')}".lower()
                if query in text_to_search:
                    results.append(e)
            if not results:
                return f"Ничего не нашел по запросу «{html.escape(query)}»."
            out = [f"🔍 <b>Результаты по «{html.escape(query)}»</b>:"]
            for e in results:
                title = await _linked(e, e.get('headline') or e['title'])
                out.append(f"#{e['id']} [{e['status']}] · {title}")
            return "\n".join(out)

        if a == "create_event":
            text = it.text or ""
            if not text:
                return "Не дал текст для создания."
            import normalizer
            local_today = (datetime.now(timezone.utc) + KLD_OFFSET).date()
            ev = await normalizer.normalize(text, "Ручное создание", local_today)
            if not ev:
                return "Не смог распознать событие из текста."
            import composer
            ev["headline"], ev["body"] = await composer.compose(ev)
            row_id = db.insert_pending(ev)
            if row_id <= 0:
                return "Такое событие уже есть в базе или источник заблокирован."
            return f"✅ Создал событие #{row_id}: {html.escape(ev.get('headline') or ev['title'])}\nПосмотри: «покажи превью {row_id}»"

        if a == "fetch_link":
            url = (it.url or "").strip()
            if not url:
                return "Не дал ссылку."
            if not url.startswith(("http://", "https://")):
                return "Поддерживаются только http:// и https:// ссылки."
            import httpx
            try:
                async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
                    resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
                    resp.raise_for_status()
                    html_doc = resp.text
                text = re.sub(r"<[^>]+>", " ", html_doc)
                text = re.sub(r"\s+", " ", text).strip()[:3000]
            except Exception:
                text = url
            import normalizer
            local_today = (datetime.now(timezone.utc) + KLD_OFFSET).date()
            ev = await normalizer.normalize(text, "По ссылке", local_today)
            if not ev:
                return "Не смог распознать событие по ссылке."
            ev["source_url"] = url
            import composer
            ev["headline"], ev["body"] = await composer.compose(ev)
            row_id = db.insert_pending(ev)
            if row_id <= 0:
                return "Такое событие уже есть в базе или источник заблокирован."
            return f"✅ Достал по ссылке #{row_id}: {html.escape(ev.get('headline') or ev['title'])}\nПосмотри: «покажи превью {row_id}»"

        ev = db.get(it.event_id) if getattr(it, "event_id", None) else None
        if not ev:
            return "Не нашёл событие — уточни, какое именно."

        if a in ("schedule", "publish") and db.board_only_source(ev):
            return "Событие из чата или непроверенного источника доступно только в афише."

        if a == "schedule":
            t = _parse_when(it.when or "")
            if not t:
                return f"Не понял время «{it.when}». Пример: «завтра 10 утра», «8 июля 18:00»."
            t = _clamp_post_at(ev, t)
            if not db.schedule_event(ev["id"], t.isoformat()):
                return "Событие больше нельзя запланировать."
            timing = _publication_timing({**ev, "status": "scheduled", "post_at": t.isoformat()})
            return f"🕒 {timing}\n{html.escape(ev.get('headline') or ev['title'])}"

        if a == "publish":
            if ev["status"] == "posted":
                return "Уже опубликовано."
            import scheduling
            if scheduling.reg_deadline_passed(ev, datetime.now(timezone.utc)):
                return (f"⚠️ Срок подачи заявки (reg_deadline={html.escape(str(ev.get('reg_deadline') or ''))}) "
                        f"уже прошёл — публикация звала бы на то, что уже нельзя "
                        f"сделать. Отредактируй перед публикацией.")
            ok = await publish(ev, automatic=False)
            return (f"✅ Опубликовано (#{ev['id']}): {html.escape(ev.get('headline') or ev['title'])}"
                    if ok else "⚠️ Не удалось опубликовать (см. лог).")

        if a == "unpost":
            dv = db.dvizh_for_event(ev["id"])
            note = "пост в канале удали вручную"
            msg_id = ev.get("post_msg_id") or (dv.get("channel_msg_id") if dv else None)
            if msg_id:
                try:
                    await (reader_client or bot).delete_messages(PUBLISH_CHANNEL, int(msg_id))
                    note = "пост удалён из канала"
                except Exception as e:
                    print(f"[assistant] unpost delete failed #{ev['id']}: {e}")
            if dv:
                db.update_dvizh(dv["id"], status="rejected")
            db.set_status(ev["id"], "rejected")
            await refresh_digest()
            await refresh_daily_board()
            return f"🚫 Снято: {html.escape(ev.get('headline') or ev['title'])}. {note}."

        if a == "reject":
            db.set_status(ev["id"], "rejected")
            return f"🗑 Пропущено: {html.escape(ev.get('headline') or ev['title'])}"

        if a == "edit_headline":
            db.update_text(ev["id"], (it.headline or "").strip(), ev.get("body") or "")
            return f"✏️ Заголовок обновлён: {html.escape(it.headline or '')}"

        if a == "edit_body":
            db.update_text(ev["id"], ev.get("headline") or ev["title"], (it.body or "").strip())
            return f"✏️ Описание обновлено для #{ev['id']}."

        if a == "edit_event":
            fields = getattr(it, "fields", {})
            if not fields:
                return "Нет полей для изменения."
            if "post_at" in fields:
                t = _parse_when(fields["post_at"])
                if not t:
                    return "Не понял новое время публикации."
                if db.board_only_source(ev) or not db.schedule_event(ev["id"], _clamp_post_at(ev, t).isoformat()):
                    return "Событие больше нельзя запланировать."
                fields.pop("post_at", None)
            if fields:
                db.update_event(ev["id"], **fields)
            return f"✅ Изменил поля для #{ev['id']}."

        if a == "swap_events":
            ev2 = db.get(getattr(it, "event_id_2", 0))
            if not ev2:
                return "Второе событие не найдено."
            if not db.swap_post_slots(ev["id"], ev2["id"]):
                return "Оба события должны быть в очереди и иметь назначенный слот."
            return f"🔄 Поменял местами время выхода #{ev['id']} и #{ev2['id']}."

        if a == "manage_event":
            st = getattr(it, "fields", {}).get("status")
            if st:
                db.set_status(ev["id"], st)
                return f"✅ Статус #{ev['id']} изменен на {st}."
            return "Не указан статус."

        return "Не понял, что сделать."

    @bot.on(events.CallbackQuery(pattern=rb"ai:(ok|no):(\d+)"))
    async def on_ai_confirm(event):
        if not _is_mod_chat(event):
            await event.answer("Нет доступа", alert=True)
            return
        decision = event.data_match.group(1).decode()
        sid = int(event.data_match.group(2))
        it = _pending_intents.pop(sid, None)
        if not it:
            await event.answer("Действие устарело", alert=True)
            return
        if decision == "no":
            await event.edit("Отменил.")
            return
        try:
            result = await _run_intent(it)
        except Exception as e:
            print(f"[assistant] run intent failed: {e}")
            result = "⚠️ Не смог выполнить (см. лог)."
        await event.edit(result, link_preview=False)

    async def _do_preview(event, ev: dict) -> None:
        """Show how the post will look + when it publishes, and auto-proofread:
        if the corrector finds fixes, offer to apply them with a button."""
        head = f"📄 <b>Предпросмотр поста</b> · {_publication_timing(ev)}"
        await event.reply(f"{head}\n\n{render.fmt(ev)}", link_preview=False)
        # proofread pass
        import composer
        try:
            fh, fb = await composer._proofread(ev.get("headline") or ev["title"],
                                               ev.get("body") or ev.get("summary") or "")
        except Exception as e:
            print(f"[assistant] preview proofread failed: {e}")
            return
        cur_h = ev.get("headline") or ev["title"]
        cur_b = ev.get("body") or ev.get("summary") or ""
        if fh.strip() == cur_h.strip() and fb.strip() == cur_b.strip():
            await event.reply("✅ Ошибок не нашёл, всё чисто.")
            return
        _pending_fixes[ev["id"]] = (fh, fb)
        diff = []
        if fh.strip() != cur_h.strip():
            diff.append(f"заголовок: «{html.escape(fh)}»")
        if fb.strip() != cur_b.strip():
            diff.append(f"описание: «{html.escape(fb)}»")
        await event.reply(
            "🔎 Нашёл, что поправить:\n" + "\n".join(diff),
            buttons=[[Button.inline("✅ Исправить", f"fix:ok:{ev['id']}".encode()),
                      Button.inline("✖️ Оставить", f"fix:no:{ev['id']}".encode())]])

    @bot.on(events.CallbackQuery(pattern=rb"fix:(ok|no):(\d+)"))
    async def on_fix(event):
        if not _is_mod_chat(event):
            await event.answer("Нет доступа", alert=True)
            return
        decision = event.data_match.group(1).decode()
        eid = int(event.data_match.group(2))
        fix = _pending_fixes.pop(eid, None)
        if not fix:
            await event.answer("Правка устарела", alert=True)
            return
        if decision == "no":
            await event.edit("Оставил как есть.")
            return
        db.update_text(eid, fix[0].strip(), fix[1].strip())
        await event.edit("✅ Исправил. Проверь: напиши «покажи как выйдет #%d»." % eid)

    async def _assist(event) -> None:
        """Interpret a free-typed mod-chat message and ask for confirmation."""
        try:
            it = await assistant.understand(event.raw_text)
        except Exception as e:
            print(f"[assistant] understand failed: {e}")
            return
        if not it or it.action == "none":
            msg = (it.summary if it and it.summary
                   else "Не понял. Попробуй: «отложи #1 на завтра 18:00», "
                        "«опубликуй Пьеху сейчас», «сними велодень», «покажи очередь».")
            await event.reply(msg)
            return

        # If user sent a photo and AI decided to edit an event, capture the photo
        if event.media and it.action == "edit_event" and getattr(it, "event_id", None):
            try:
                import config
                config.MEDIA_DIR.mkdir(exist_ok=True)
                media_path = await event.download_media(file=str(config.MEDIA_DIR))
                if media_path:
                    if getattr(it, "fields", None) is None:
                        it.fields = {}
                    it.fields["media_path"] = media_path
            except Exception as e:
                print(f"[moderator] assist media download failed: {e}")

        # read-only actions: no confirmation needed, run immediately. The
        # schedule can exceed Telegram's 4096-char limit, so send it in pieces.
        if it.action in ("show_pending", "show_posted", "show_scheduled", "search_events"):
            for part in _chunks(await _run_intent(it)):
                await event.reply(part, link_preview=False)
            return
        if it.action == "preview":
            ev = db.get(it.event_id) if it.event_id else None
            if not ev:
                await event.reply("Не нашёл событие для превью — уточни, какое.")
            else:
                await _do_preview(event, ev)
            return
        if it.action in ("advise", "chat"):
            await event.reply(it.reply or it.summary or "...",
                              link_preview=False)
            return
        if it.action == "recommend_schedule":
            plan = it.schedule or []
            # keep only proposals we can resolve to a real event + a valid time
            valid = []
            for p in plan:
                ev = db.get(p.event_id)
                t = _parse_when(p.when or "")
                if ev and t:
                    t = _clamp_post_at(ev, t)
                    valid.append((p.event_id, t, ev, p.reason))
            if not valid:
                await event.reply(it.reply or "Не смог собрать расписание — уточни, что расставить.")
                return
            valid.sort(key=lambda x: x[1])
            _pending_plans[event.sender_id] = [(eid, t.isoformat()) for eid, t, _, _ in valid]
            lines = ["🗓 <b>Предлагаю такое расписание:</b>"]
            for eid, t, ev, reason in valid:
                lines.append(f"#{eid} · 📤 {_local(t.isoformat())} · "
                             f"{html.escape(ev.get('headline') or ev['title'])}"
                             + (f"\n   <i>{html.escape(reason)}</i>" if reason else ""))
            if it.summary:
                lines.append(f"\n{html.escape(it.summary)}")
            parts = _chunks("\n".join(lines))
            # the Apply/Cancel buttons ride on the last chunk
            for part in parts[:-1]:
                await event.reply(part, link_preview=False)
            await event.reply(
                parts[-1],
                buttons=[[Button.inline("✅ Поставить всё", f"plan:ok:{event.sender_id}".encode()),
                          Button.inline("✖️ Отмена", f"plan:no:{event.sender_id}".encode())]])
            return
        _pending_intents[event.sender_id] = it
        await event.reply(
            f"Понял: {html.escape(it.summary or 'выполнить действие')}\nДелаю?",
            buttons=[[Button.inline("✅ Да", f"ai:ok:{event.sender_id}".encode()),
                      Button.inline("✖️ Отмена", f"ai:no:{event.sender_id}".encode())]])

    @bot.on(events.CallbackQuery(pattern=rb"plan:(ok|no):(\d+)"))
    async def on_plan(event):
        if not _is_mod_chat(event):
            await event.answer("Нет доступа", alert=True)
            return
        decision = event.data_match.group(1).decode()
        sid = int(event.data_match.group(2))
        plan = _pending_plans.pop(sid, None)
        if not plan:
            await event.answer("План устарел", alert=True)
            return
        if decision == "no":
            await event.edit("Отменил план.")
            return
        done = 0
        for eid, iso in plan:
            ev = db.get(eid)
            if ev and not db.board_only_source(ev) and db.schedule_event(eid, iso):
                done += 1
        await event.edit(f"✅ Расставил {done} постов по расписанию. Проверь: «покажи расписание».")

    if SEED_COMMENT_ENABLED and DISCUSSION_CHAT:
        seed_lock = asyncio.Lock()

        @bot.on(events.NewMessage(chats=int(DISCUSSION_CHAT)))
        async def on_discussion_forward(event):
            """Only respond to the linked channel's own automatic forward."""
            msg = event.message
            fwd = getattr(msg, "fwd_from", None)
            cp = getattr(fwd, "channel_post", None)
            origin = getattr(getattr(fwd, "from_id", None), "channel_id", None)
            if not cp or not origin or getattr(msg, "sender_id", None) != utils.get_peer_id(fwd.from_id):
                return
            if await bot.get_peer_id(PUBLISH_CHANNEL) != msg.sender_id:
                return
            async with seed_lock:
                text = db.seed_take(cp)
                if not text:
                    return
                import composer
                if text not in composer.seed_options(msg.raw_text or "", db.seed_recent()):
                    print(f"[seed] skipped stale or repeated reply for {cp}")
                    return
                try:
                    await bot.send_message(int(DISCUSSION_CHAT), text, parse_mode=None,
                                           reply_to=msg.id, link_preview=False)
                except Exception as exc:
                    print(f"[moderator] seed comment failed: {type(exc).__name__}")
                    return
                db.seed_remember(cp, text)
                print(f"[moderator] seed comment sent for post {cp}")

    community.attach(bot)  # "Пойду" + /dvizh + forum-topic coordination threads

    growth.init()
    bot._workers = (programme_worker, growth.worker(bot, reader_client), moderation_worker, scheduler_worker, digest_worker,
                    deadletter_worker, geocoder_worker, heartbeat_worker,
                    cleanup_worker, daily_board_worker, evening_preview_worker,
                    qa_worker, channel_features.attach(bot, reader_client))
    return bot
