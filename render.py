"""
Pure post/digest formatting — no Telegram, no I/O. Imported by the bot AND by
test_pipeline.py so you can preview exactly what would be published.

HTML parse mode. Everything user/LLM-derived is html.escape'd.
"""

import html
import re
import urllib.parse
from collections import Counter
from datetime import date as _date, datetime, timedelta, timezone

import db
import editorial
import programme
import venues
from config import CHANNEL_URL, CHANNEL_TITLE, DIGEST_DAYS, CITY, PUBLISH_CHANNEL, CHAT, BOT_APP_LINK, POST_HASHTAGS, TZ_OFFSET_HOURS

_CHAT_URL = f"https://t.me/{CHAT[1:]}" if CHAT.startswith("@") else ""

_WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
_MONTHS = ("", "января", "февраля", "марта", "апреля", "мая", "июня",
           "июля", "августа", "сентября", "октября", "ноября", "декабря")


def human_when(date_iso: str | None, time: str | None) -> str:
    """'2026-07-09' + '19:00' -> 'четверг, 9 июля, 19:00'."""
    parts = []
    try:
        d = _date.fromisoformat(date_iso)
        parts.append(f"{_WEEKDAYS[d.weekday()]}, {d.day} {_MONTHS[d.month]}")
    except Exception:
        if date_iso:
            parts.append(date_iso)
    if time:
        parts.append(time)
    return ", ".join(parts) if parts else "дата уточняется"


def human_range(date_iso: str | None, date_end: str | None, time: str | None) -> str:
    """Single day -> human_when; a multi-day run -> 'с 9 по 14 июля' (no time,
    since opening hours of an exhibition/festival vary day to day)."""
    if not date_end or date_end == date_iso:
        return human_when(date_iso, time)
    try:
        d1 = _date.fromisoformat(date_iso)
        d2 = _date.fromisoformat(date_end)
    except Exception:
        return human_when(date_iso, time)
    if d1.month == d2.month:
        return f"с {d1.day} по {d2.day} {_MONTHS[d2.month]}"
    return f"с {d1.day} {_MONTHS[d1.month]} по {d2.day} {_MONTHS[d2.month]}"


def human_date(date_iso: str | None) -> str:
    """'2026-07-09' -> 'четверг, 9 июля' (day header for the digest)."""
    try:
        d = _date.fromisoformat(date_iso)
        return f"{_WEEKDAYS[d.weekday()]}, {d.day} {_MONTHS[d.month]}"
    except Exception:
        return date_iso or "дата уточняется"


CATEGORY_EMOJI = {
    "разговорный клуб": "🗣", "настолки": "🎲", "шахматы": "♟", "киноклуб": "🎬",
    "вечеринка/бар": "🍸", "концерт/музыка": "🎸", "стендап/комедия": "🎤",
    "квиз": "🧠", "лекция/мастер-класс": "🎓", "выставка": "🖼",
    "ярмарка/маркет": "🛍", "фестиваль": "🎪", "экскурсия": "🚶", "танцы": "💃",
    "спорт/актив": "🏃", "выезд/поездка": "🧭", "нетворкинг": "🤝",
    "детское": "🧸", "волонтёрство": "🤲", "другое": "📌",
}

# clickable hashtags for navigation by activity type.
# Branded with a unique #Кёниг_ prefix so tapping surfaces (almost) only this
# channel's posts instead of dumping into Telegram's global hashtag search.
CATEGORY_TAG = {
    "разговорный клуб": "#Кёниг_Разговорный", "настолки": "#Кёниг_Настолки",
    "шахматы": "#Кёниг_Шахматы", "киноклуб": "#Кёниг_Кино",
    "вечеринка/бар": "#Кёниг_Вечеринка", "концерт/музыка": "#Кёниг_Концерт",
    "стендап/комедия": "#Кёниг_Стендап", "квиз": "#Кёниг_Квиз",
    "лекция/мастер-класс": "#Кёниг_Лекция", "выставка": "#Кёниг_Выставка",
    "ярмарка/маркет": "#Кёниг_Маркет", "фестиваль": "#Кёниг_Фест",
    "экскурсия": "#Кёниг_Экскурсия", "танцы": "#Кёниг_Танцы",
    "спорт/актив": "#Кёниг_Спорт", "выезд/поездка": "#Кёниг_Выезд",
    "нетворкинг": "#Кёниг_Нетворкинг", "детское": "#Кёниг_Детям",
    "волонтёрство": "#Кёниг_Волонтёрство", "другое": "#Кёниг_Движ",
}

_PHONE_RE = re.compile(r"^[\d\s\-\+\(\)]{6,}$")


def footer() -> str:
    if not CHANNEL_URL:
        return ""
    line = f'📢 <a href="{html.escape(CHANNEL_URL)}">{html.escape(CHANNEL_TITLE)}</a>'
    if _CHAT_URL:
        line += f' · 💬 <a href="{html.escape(_CHAT_URL)}">чат</a>'
    return "\n\n" + line

PUBLIC_MAP = "https://niche.alhe.me/kld-map/"


def maps_link(place: str, reg: dict | None = None) -> str:
    """Prefer the venue's exact Yandex Maps org card (from the registry)."""
    if reg and reg.get("maps"):
        return reg["maps"]
    canonical = reg.get("canonical") if reg else None
    if canonical and canonical.lower() not in (place or "").lower():
        query = canonical
    else:
        query = place
    if not re.search(r"\b(?:Зеленоградск|Светлогорск|Янтарный|Балтийск|Пионерский|Гвардейск|Черняховск|Гурьевск|Советск|Калининград)\b", query, re.I):
        query = f"{CITY} {query}"
    return "https://yandex.ru/maps/?text=" + urllib.parse.quote(query)

def webapp_link(ev_id: int) -> str:
    return f"{BOT_APP_LINK}?startapp=ev_{ev_id}"


def admission_link_conflicts(ev: dict, value: str | None) -> bool:
    value = (value or "").strip()
    if not value:
        return False
    if "…" in value or "..." in value:
        return True
    try:
        host = urllib.parse.urlsplit(value if "://" in value else "//" + value).hostname or ""
    except ValueError:
        return True
    if host == "quizplease.ru" or host.endswith(".quizplease.ru"):
        title = f"{ev.get('title') or ''} {ev.get('headline') or ''}"
        return not re.search(r"квиз|quiz", title, re.I)
    return False


def _contact_url(contact: str) -> str | None:
    c = contact.strip()
    if c.startswith("http://") or c.startswith("https://"):
        return c
    if c.startswith("@"):
        return f"https://t.me/{c[1:]}"
    if _PHONE_RE.match(c):
        return "tel:" + re.sub(r"[^\d\+]", "", c)
    if "t.me" in c or "instagram.com" in c:
        return f"https://{c}"
    return None


def _venue_links(ev: dict, reg: dict | None) -> str:
    e = html.escape
    parts = []
    if reg:
        if reg.get("tg"):
            parts.append(f'<a href="{e(venues.handle_to_url(reg["tg"]))}">TG места</a>')
        if reg.get("instagram"):
            parts.append(f'<a href="{e(venues.handle_to_url(reg["instagram"]))}">инста</a>')
    elif ev.get("venue_link"):
        url = venues.handle_to_url(ev["venue_link"])
        if url:
            parts.append(f'<a href="{e(url)}">канал места</a>')
    return " · ".join(parts)


_SITE_ANCHOR_RE = re.compile(r"\b(сайт[аеу]?|ссылк[аеу]|онлайн)\b", re.IGNORECASE)


def _embed_link_in_reg(reg_text: str, url: str) -> str | None:
    """If reg_text mentions 'сайте'/'сайт'/'ссылке'/'онлайн', wrap that word in <a href>."""
    m = _SITE_ANCHOR_RE.search(reg_text)
    if not m:
        return None
    e = html.escape
    before = e(reg_text[:m.start()])
    word = e(m.group(0))
    after = e(reg_text[m.end():])
    return f'{before}<a href="{e(url)}">{word}</a>{after}'


def _registration_line(ev: dict, ticket_url: str | None = None, *, link_label: str = "билеты") -> str | None:
    """💰 price + 🎟 how-to-register (contact clickable). A ticket/registration link
    is embedded directly into 'сайте'/'ссылке' when present, or folded into the same 🎟 line."""
    e = html.escape
    bits = []
    if ev.get("price"):
        bits.append(f"💰 {e(ev['price'])}")
    reg = ev.get("reg_info")
    contact = ev.get("reg_contact")
    if reg or contact:
        contact_url = _contact_url(contact) if contact else None
        link_for_word = ticket_url or (contact_url if contact_url and contact_url.startswith(("http://", "https://")) else None)
        embedded = _embed_link_in_reg(reg, link_for_word) if (reg and link_for_word) else None
        if embedded:
            piece = "🎟 " + embedded
            if contact and contact_url != link_for_word:
                piece += ": " + (f'<a href="{e(contact_url)}">{e(contact)}</a>' if contact_url else e(contact))
            if ticket_url and ticket_url != link_for_word and ticket_url != contact_url:
                piece += f' · <a href="{e(ticket_url)}">{link_label}</a>'
        else:
            piece = "🎟 " + (e(reg) if reg else "запись")
            if contact:
                piece += ": " + (f'<a href="{e(contact_url)}">{e(contact)}</a>' if contact_url else e(contact))
            if ticket_url and ticket_url != contact_url:
                anchor = f'<a href="{e(ticket_url)}">{link_label}</a>'
                if not contact and link_label == "регистрация" and re.fullmatch(
                    r"(?:по регистрации|регистрация обязательна|нужна предзапись|нужна регистрация)", reg or "", re.I
                ):
                    piece = "🎟 " + anchor
                else:
                    piece += " · " + anchor
        bits.append(piece)
    return "\n".join(bits) if bits else None


_GLUED_PREP_RE = re.compile(r"\b(в|на|к|с|у|о|из|от|по|за|до|без|для)(?=[A-ZА-ЯЁ]{2,})")
_FIXES = (
    (re.compile(r"[ \t]{2,}"), " "),                                   # double spaces
    (re.compile(r"([,;:!?])(?=[A-Za-zА-Яа-яЁё])"), r"\1 "),            # no space after punctuation
    (re.compile(r"\b([а-яё]{3,})\.(?=[А-ЯЁ])"), r"\1. "),               # 'слово.Слово'
    (re.compile(r"\s+([,.;:!?])"), r"\1"),                              # space before punctuation
)


def clean_text(s: str | None) -> str | None:
    """Mechanical fixes the proofreader keeps missing: stray HTML entities, glued
    prepositions ('вЧИЛ'), double spaces, missing spaces after punctuation."""
    if not s:
        return s
    prev = None
    while prev != s:  # '&amp;amp;' style double-escaping
        prev, s = s, html.unescape(s)
    s = _GLUED_PREP_RE.sub(lambda m: m.group(1) + " ", s)
    for rx, rep in _FIXES:
        s = rx.sub(rep, s)
    return s.strip()


def lint(ev: dict) -> list[str]:
    """Problems a human should see before this goes out; empty list = clean.
    Does not change anything (clean_text does the mechanical part)."""
    out = []
    head, body = ev.get("headline") or ev.get("title") or "", ev.get("body") or ev.get("summary") or ""
    text = f"{head} {body}"
    if body.count("«") != body.count("»"):
        out.append("не закрыты кавычки « »")
    if re.search(r"\d[\d\s]*\s?(₽|руб)", body):
        out.append("цена повторена в тексте (она уже в строке 💰/🎟)")
    if re.search(r"\b\d{1,2}[:.]\d{2}\b", body) and ev.get("time"):
        out.append("время повторено в тексте (оно уже в строке 🗓)")
    if re.search(r"[A-Za-z]{4,}", re.sub(r"https?://\S+", "", body)):
        out.append("латиница в тексте")
    if not ev.get("place"):
        out.append("нет места")
    if len(text) > 900:
        out.append("слишком длинный текст")
    local_today = datetime.now(timezone(timedelta(hours=TZ_OFFSET_HOURS))).date().isoformat()
    if ev.get("date") and (ev.get("date_end") or ev["date"]) < local_today:
        out.append("дата уже в прошлом")
    import scheduling
    if scheduling.has_date_weekday_conflict(ev):
        out.append("в источнике день недели не совпадает с датой")
    return out


def _post_date(ev):
    start, end, clock = ev.get("date"), ev.get("date_end"), ev.get("time")
    if end and end != start:
        span = human_range(start, end, None)
        hours = re.findall(rf"ежедневно\s+с\s+({programme.CLOCK})\s+до\s+({programme.CLOCK})",
                           ev.get("raw_text") or "", re.I)
        if len(hours) == 1 and hours[0][0] == clock:
            span += f" · ежедневно {clock}–{hours[0][1]}"
        return span
    try:
        d = _date.fromisoformat(start)
    except (TypeError, ValueError):
        return human_when(start, clock)
    return f"{d.day} {_MONTHS[d.month]}, {_WEEKDAYS[d.weekday()]}" + (f" · {clock}" if clock else "")


def _age_note(ev):
    raw = ev.get("raw_text") or ""
    ages = re.findall(r"(?<![\w+])(?:0|6|12|14|16|18|21)\+(?!\w)", raw)
    if len(ages) != 1 or re.search(r"расписание|афиша на|подборка|(?:\d{1,2}\s*[./]\s*\d{2}\b.*\n.*){2}", raw, re.I):
        return ""
    if len(re.findall(programme.CLOCK, raw)) > 1 and not re.search(r"(?i)окончание|конец игры|сбор гостей|сбор в", raw, re.I):
        return ""
    age = ages[0]
    if any(age in (ev.get(k) or "") for k in ("body", "headline", "price", "reg_info")):
        return ""
    if not re.search(r"(?im)(?:^\s*|возраст\w*[: ]+|\(|\s)" + re.escape(age) + r"(?:[.,)]?\s*$|\))", raw):
        return ""
    return ("рекомендуется " if re.search(r"рекоменд\w* возраст", raw, re.I) else "") + age


def _post_admission(ev):
    e = html.escape
    price, reg = (ev.get("price") or "").strip(), (ev.get("reg_info") or "").strip()
    source = ev.get("source_url")
    contact = ev.get("reg_contact") or ""
    if admission_link_conflicts(ev, contact):
        contact = ""
    target = _contact_url(contact) if contact else None
    url = ev.get("url")
    if url == source or admission_link_conflicts(ev, url) or not re.match(r"https?://", url or ""):
        url = None
    free = bool(re.search(r"бесплатн|свободн", price + " " + reg, re.I))
    signup = needs_signup({**ev, "reg_contact": contact})
    if free and not signup:
        url = target = None
        if contact.startswith(("http://", "https://")):
            contact = ""
        if re.fullmatch(r"(?:свободный вход|вход свободный|вход бесплатный|бесплатный вход|бесплатно)[.!]?", reg, re.I):
            price, reg = "вход свободный", ""
    links = []
    def anchor(u, label):
        return f'<a href="{e(u)}">{e(label)}</a>'
    if url and url != target:
        ticket = re.search(r"билет|купить|касс", reg, re.I)
        if free or re.search(r"регистрац|запис|брон", reg, re.I):
            label = "Записаться"
        elif ticket:
            label = "Купить билет"
        else:
            label = "Условия участия"
        links.append(anchor(url, label))
    if target and target != source:
        label = contact if contact.startswith("@") or target.startswith("tel:") else "Записаться"
        if re.fullmatch(r"билеты на сайте", reg, re.I):
            label = "Купить билет"
        links.append(anchor(target, label))
    elif contact and not target:
        reg = " ".join(filter(None, (reg, contact)))
    if links and reg in (url, target, source):
        reg = ""
    if links and re.fullmatch(r"билеты на сайте|по записи|по регистрации|запись|регистрация", reg, re.I):
        reg = ""
    if source:
        links.append(anchor(source, "Подробнее"))
    facts = [e(x) for x in (price, _age_note(ev), reg) if x]
    lines = ["🎟 " + " · ".join(facts)] if facts else []
    if links:
        lines.extend(["", " · ".join(links)])
    return lines


def fmt(ev: dict, *, afisha_links: tuple[str | None, str | None] | None = None) -> str:
    """The published post."""
    e = html.escape
    emoji = CATEGORY_EMOJI.get(ev.get("category"), "📌")
    headline = ev.get("headline") or ev.get("title") or "Событие"
    body = ev.get("body") or ev.get("summary") or ""

    lines = []
    if ev.get("_pick"):
        lines += ["⭐ <b>Выбор недели</b>", ""]
    if re.search(r"\b(?:роман[ае]?|книг[аеуи]|литератур\w*|книжн\w*)\b", headline + " " + body, re.I) and ev.get("category") == "лекция/мастер-класс":
        emoji = "📚"
    lines += [f"{emoji} <b>{e(headline)}</b>", ""]
    if body:
        lines += [e(body), ""]
    lines.append(f"<b>{e(_post_date(ev))}</b>")
    import local_geo
    venue = local_geo.exact_venue(ev.get("place") or "")
    if ev.get("place"):
        point = local_geo.event_point(ev)
        location = (f"https://yandex.ru/maps/?pt={point[1]},{point[0]}&z=17" if point
                    else maps_link(ev["place"], venue))
        note = local_geo.warning(ev)
        if note:
            lines.append("⚠️ "+e(note))
        display_place = ev["place"]
        if display_place == "замок Тапиау Янтарный комбинат, г. Гвардейск":
            display_place = "Замок Тапиау, Гвардейск"
        if point and not re.search(r"\d",display_place) and re.search(r"\d",point[2]):
            display_place += ", " + point[2]
        lines.append(f'📍 <a href="{e(location)}">{e(display_place)}</a>')
    lines.extend(_post_admission(ev))
    board_url, digest_url = afisha_links if afisha_links is not None else (_daily_board_link(), _digest_board_link())
    nav = [(board_url, "Сегодня"), (digest_url, "Неделя"), (PUBLIC_MAP, "Карта")]
    lines += ["", "📅 " + " · ".join(f'<a href="{e(url)}">{label}</a>' for url, label in nav if url)]
    if POST_HASHTAGS:
        lines.extend(["", CATEGORY_TAG.get(ev.get("category"), "#Кёниг_Движ")])
    return "\n".join(lines)


def _channel_post_url(msg_id: int) -> str | None:
    """Public link to a specific post in PUBLISH_CHANNEL (@username or -100… id)."""
    if not PUBLISH_CHANNEL or not msg_id:
        return None
    ch = str(PUBLISH_CHANNEL)
    if ch.startswith("@"):
        return f"https://t.me/{ch[1:]}/{msg_id}"
    if ch.lstrip("-").isdigit():
        internal = ch.replace("-100", "", 1).lstrip("-")
        return f"https://t.me/c/{internal}/{msg_id}"
    return None


def _board_url(raw_id: str | None) -> str | None:
    try:
        return _channel_post_url(int(raw_id))
    except (TypeError, ValueError):
        return None


def _daily_board_link() -> str | None:
    username = db.get_meta("public_bot_username")
    return f"https://t.me/{username}?start=today" if username else None


def _digest_board_link() -> str | None:
    return _board_url(db.get_meta("digest_msg_id"))


def _digest_link(ev: dict) -> str | None:
    """Where a digest line should jump to: the published channel post if we have
    its id; else the legacy dvizh record; else the original announcement — so
    every entry is clickable."""
    if ev.get("post_msg_id"):
        url = _channel_post_url(ev["post_msg_id"])
        if url:
            return url
    legacy_id = ev.get("board_post_id")
    if "board_post_id" not in ev and ev.get("id"):
        legacy_id = (db.dvizh_for_event(ev["id"]) or {}).get("channel_msg_id")
    if legacy_id:
        return _channel_post_url(legacy_id)
    for url in (ev.get("source_url"), ev.get("url")):
        if (url and not admission_link_conflicts(ev, url) and url.startswith(("https://", "http://"))
                and not url.startswith(("https://t.me/c/", "http://t.me/c/"))):
            return url
    return None


def _closing_badge(ev: dict, ref_day: str | None = None) -> str:
    """Short urgency hint when a multi-day run ends today/tomorrow or reg_deadline is imminent."""
    today_iso = ref_day or datetime.now(timezone(timedelta(hours=TZ_OFFSET_HOURS))).date().isoformat()
    try:
        today_d = _date.fromisoformat(today_iso)
    except ValueError:
        return ""
    end = ev.get("date_end")
    if end and end != ev.get("date"):
        try:
            de = _date.fromisoformat(end)
            if de == today_d:
                return " <i>(последний день)</i>"
            if de == today_d + timedelta(days=1):
                return " <i>(до завтра)</i>"
            return f" <i>(до {de.day:02d}.{de.month:02d})</i>"
        except ValueError:
            pass
    dl = ev.get("reg_deadline")
    if dl:
        try:
            ddl = _date.fromisoformat(dl)
            if 0 <= (ddl - today_d).days <= 1:
                return f" <i>(⏳ запись до {ddl.day:02d}.{ddl.month:02d})</i>"
        except ValueError:
            pass
    return ""


def short_title(ev):
    label = editorial.title(ev).strip()
    place = (ev.get("place") or "").split(",")[0].strip()
    if place:
        label = re.sub(r"\s+(?:в|на)\s+" + re.escape(place) + "$", "", label, flags=re.I)
    return re.sub(r" в Третьяковке$", "", label) if "третьяков" in place.lower() else label


def needs_signup(ev):
    reg = ev.get("reg_info") or ""
    if re.search(r"без (?:регистрации|записи)|не (?:нужна|требуется)", reg, re.I):
        return False
    return bool(ev.get("reg_contact") or re.search(r"регистрац|запис|брон", reg, re.I))


def _section(ev):
    if ev.get("date_end") and ev["date_end"] != ev.get("date"):
        return 2
    return 0 if re.fullmatch(programme.CLOCK, ev.get("time") or "") else 1


def _order(ev):
    return (_section(ev), ev.get("date_end") if _section(ev)==2 else ev.get("time") or "", editorial.title(ev))


def _daily_event_line(ev: dict, ref_day: str | None = None, *, grouped=False) -> str:
    emoji = CATEGORY_EMOJI.get(ev["category"], "🔹")
    t = ev.get("time") if _section(ev)==0 else ("" if grouped else "Время уточняется ·")
    title = html.escape(short_title(ev) if ev.get("_show_place") else programme.label(ev,editorial.title(ev)))
    link = _digest_link(ev)
    if link:
        title = f'<a href="{html.escape(link)}">{title}</a>'
    end = ev.get("date_end")
    badge = _closing_badge(ev, ref_day)
    if badge:
        hours = re.search(r"ежедневно с (\d{2}:\d{2}) до (\d{2}:\d{2})",ev.get("raw_text") or "",re.I)
        if hours and end and end != ev.get("date") and ev.get("time")==hours[1]:
            title += f" · {hours[1]}–{hours[2]}"
        title += badge
        if end and end != ev.get("date"):
            return f"{emoji} {title}"
    return " ".join(x for x in (emoji,t,title) if x)


def board_safe(rows: list[dict]) -> list[dict]:
    """Hide unreviewed pending events whose source text contradicts its own date/weekday
    (e.g. '28.11 пятница' when 28.11 is Saturday) until a moderator fixes or confirms them."""
    import scheduling
    return programme.distinct(editorial.unique([
        ev for ev in rows
        if not scheduling.medical_service(ev)
        and not programme.online_release(ev) and not scheduling.listing_lacks_description(ev)
        and (ev.get("status") not in ("pending", "scheduled") or not scheduling.has_date_weekday_conflict(ev))
    ]))


def daily_board_text(rows: list, target_date: str | None = None, *,
                     favorite_categories: list[str] | set[str] | None = None) -> str:
    """Today-only board — auto-posted+pinned each morning (daily_board_worker
    in moderator.py), then auto-unpinned once the day it covers is over.
    Opens with the date and puts the sharing prompt after the programme.
    When `favorite_categories` is given (for personal DM digests), matching
    events are highlighted first under 'По вашим интересам'."""
    rows = sorted(board_safe(rows), key=_order)
    db.load_board_post_ids(rows)
    map_link = (f'🗺 <a href="{html.escape(PUBLIC_MAP)}"><b>Открыть афишу на карте</b></a>'
                if PUBLIC_MAP else "")
    if not rows:
        empty_title = "Афиша на сегодня" if not target_date or target_date == digest_days()[0] else "Афиша · " + human_date(target_date)
        return (f"📅 <b>{empty_title}</b>\n\n{map_link}\n\n"
                "Пока пусто — загляни попозже." + footer())
    heading = html.escape(human_date(target_date or rows[0]["date"]))
    out = [f"📅 <b>Афиша на сегодня, {heading}</b>"]
    day = target_date or rows[0]["date"]
    if day != digest_days()[0]:
        out[0] = f"📅 <b>Афиша · {heading}</b>"
    starts = Counter(
        ev["time"] for ev in rows
        if ev.get("date") == day
        and ev.get("date_end") in (None, "", day)
        and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", ev.get("time") or "")
    )
    if starts:
        time, count = min(starts.items(), key=lambda pair: (-pair[1], pair[0]))
        if count >= 3:
            ending = "вариантов"
            if count % 10 == 1 and count % 100 != 11:
                ending = "вариант"
            elif 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
                ending = "варианта"
            out.append(f"В <b>{time}</b> сразу {count} {ending}.")
    if map_link:
        out.append(map_link)
    favs = set(favorite_categories or ())
    for index, caption in enumerate(("", "Время уточняется", "Уже идут")):
        group = [ev for ev in rows if _section(ev)==index]
        if not group:
            continue
        out.append("")
        if index:
            out.append(("🕐 " if index==1 else "🖼 ") + f"<b>{caption}</b>")
        preferred = [ev for ev in group if ev.get("category") in favs]
        others = [ev for ev in group if ev.get("category") not in favs]
        if preferred:
            out.append("⭐ <b>По вашим интересам</b>")
            out.extend(_daily_event_line(ev,day,grouped=True) for ev in preferred)
            if others:
                out.extend(("", "<b>Остальные события</b>"))
        out.extend(_daily_event_line(ev,day,grouped=True) for ev in others)
    return "\n".join(out) + _submit_cta() + footer()


def evening_preview_text(rows: list, target_date: str) -> str:
    """Sent to MOD_CHAT the evening before, listing the FULL next day's plan
    (see db.full_plan_for_date — includes events whose own channel post
    hasn't fired yet) with time + place on every line, so there's enough to
    hand-build a poster image for tomorrow ahead of time, not just once
    tomorrow's own posts start landing."""
    heading = html.escape(human_date(target_date))
    if not rows:
        return f"🌙 <b>План на завтра, {heading}</b>\n\nПока пусто."
    out = [f"🌙 <b>План на завтра, {heading}</b> (для картинки-афиши)\n"]
    for ev in rows:
        emoji = CATEGORY_EMOJI.get(ev.get("category"), "🔹")
        t = ev.get("time") or "—"
        title = html.escape(ev.get("headline") or ev["title"])
        place = html.escape(ev.get("place") or "")
        line = f"{emoji} {t}  {title}"
        if place:
            line += f" — {place}"
        out.append(line)
    return "\n".join(out)


def digest_caption() -> str:
    """Short caption for the weekly poster image (a photo caption is capped at 1024
    chars, the full list lives in the pinned week board)."""
    board = _digest_board_link()
    details = (f'<a href="{html.escape(board)}">Расписание и ссылки на события</a>'
               if board else "Расписание и ссылки на события — в закрепе.")
    return "🎪 <b>Афиша недели</b>\n" + details + footer()


def digest_days() -> list[str]:
    today = datetime.now(timezone(timedelta(hours=TZ_OFFSET_HOURS))).date()
    return [(today + timedelta(days=i)).isoformat() for i in range(DIGEST_DAYS)]


def _submit_cta() -> str:
    username = db.get_meta("public_bot_username")
    if not username:
        return ""
    return f'\n\n➕ <a href="https://t.me/{html.escape(username)}?start=submit">Прислать своё событие</a>'


_FREE_EVENT_RE = re.compile(r"бесплат|свободн|донат|free|\b0\s*(?:₽|руб)", re.IGNORECASE)
_PAID_NUM_RE = re.compile(r"(\d[\d\s]*)\s*(?:₽|руб)", re.IGNORECASE)
_PAID_ENTRY_RE = re.compile(r"при\s+(?:покупке|оплате)|по\s+(?:входному|купленному)\s+билету|по\s+билету\s+(?:в\s+музей|на\s+выставку)|обязательн\w*\s+(?:депозит|донат|заказ)|от\s+0\s*(?:₽|руб)", re.I)
_REGISTRATION_REQUIRED_RE = re.compile(r"\b(?:по\s+(?:предварительной\s+)?(?:записи|регистрации)|(?:нужна|необходима|обязательна)\s+(?:запись|регистрация))\b", re.I)


def is_free_event(ev: dict) -> bool:
    """True if price/reg_info indicates free admission or donation-based entry (and no nonzero price)."""
    price = (ev.get("price") or "").strip()
    reg = (ev.get("reg_info") or "").strip()
    source = ev.get("raw_text") or ""
    if re.search(r"билет\w* без комиссии|покупайте билет", source, re.I) and not re.search(
            r"вход свободный|бесплатн\w* вход|вход бесплатн", source, re.I):
        return False
    if _PAID_ENTRY_RE.search(f"{price} {reg}"):
        return False
    for m in _PAID_NUM_RE.finditer(f"{price} {reg}"):
        digits = re.sub(r"\D", "", m.group(1))
        if digits and int(digits) > 0:
            return False
    return bool(_FREE_EVENT_RE.search(f"{price} {reg}"))


def weekend_dates(today: _date | None = None) -> tuple[str, str]:
    """Return (saturday_iso, sunday_iso) for the upcoming/current weekend."""
    if today is None:
        today = datetime.now(timezone(timedelta(hours=TZ_OFFSET_HOURS))).date()
    dow = today.weekday()  # Mon=0 .. Sat=5, Sun=6
    if dow == 6:  # Sunday -> this weekend (yesterday + today)
        sat = today - timedelta(days=1)
        sun = today
    else:
        sat = today + timedelta(days=5 - dow)
        sun = sat + timedelta(days=1)
    return sat.isoformat(), sun.isoformat()


def weekend_top_text(rows: list, sat: str, sun: str, *, compact: bool = False) -> str:
    """Curated Friday post: top-5 picks for Saturday & Sunday.
    `compact=True` shortens summaries so the post fits inside Telegram's 1024-char
    photo caption alongside the Nano Banana cover."""
    try:
        ds, du = _date.fromisoformat(sat), _date.fromisoformat(sun)
        if ds.month == du.month:
            span = f"{ds.day}–{du.day} {_MONTHS[du.month]}"
        else:
            span = f"{ds.day} {_MONTHS[ds.month]} – {du.day} {_MONTHS[du.month]}"
    except Exception:
        span = f"{sat} – {sun}"
    out = [f"🔥 <b>Куда на выходные ({html.escape(span)})</b>", ""]
    if not rows:
        out.append("Пока тихо — загляни ближе к вечеру.")
        return "\n".join(out) + _submit_cta() + footer()
    max_sum = 75 if compact else 160
    for i, ev in enumerate(rows[:5], 1):
        emoji = CATEGORY_EMOJI.get(ev.get("category"), "📌")
        title = html.escape(short_title(ev))
        link = _digest_link(ev)
        if link:
            title = f'<a href="{html.escape(link)}">{title}</a>'
        when = human_range(ev.get("date"), ev.get("date_end"), ev.get("time"))
        meta = [when]
        if ev.get("place"):
            meta.append(ev["place"].split(",")[0] if compact else ev["place"])
        if ev.get("price"):
            meta.append(ev["price"])
        if needs_signup(ev):
            meta.append("по записи")
        out.append(f"{i}. {emoji} <b>{title}</b>")
        out.append(f"   {html.escape(' · '.join(meta))}")
        summary = (ev.get("summary") or "").strip()
        if summary and not compact:
            out.append(f"   <i>{html.escape(summary[:max_sum])}</i>")
        out.append("")
    out.append("Перешли тому, с кем пойдёшь на выходных 👉")
    return "\n".join(out).rstrip() + _submit_cta() + footer()


def confirmed_free(ev):
    """Price inferred from a missing price or commission wording is insufficient."""
    if not is_free_event(ev):
        return False
    source = ev.get("raw_text") or ""
    return bool(re.search(
        r"\b(?:бесплатно|бесплатн(?:ый|ая|ые|ое)\s+(?:вход|концерт|участие|регистрация|занятие|мероприятие)|"
        r"вход\s+(?:свободн\w*|бесплатн\w*)|свободн\w*\s+вход|участие\s+бесплатн\w*|"
        r"донат\w*|free\s+entry|(?<![\d ])0\s*(?:₽|руб))", source, re.I))


def free_roundup_rows(now: datetime, *, include_grand: bool = False) -> list[dict]:
    import scheduling

    local_day = now.astimezone(timezone(timedelta(hours=TZ_OFFSET_HOURS))).date()
    today = local_day.isoformat()
    rows = [ev for ev in db.upcoming(limit=500, days=6 - local_day.weekday(), start_date=today)
            if confirmed_free(ev) and (include_grand or not ev.get("is_grand"))
            and not scheduling.reg_deadline_passed(ev, now)
            and (ev.get("date_end") and ev["date_end"] > ev["date"]
                 or not scheduling.has_ended(ev, now))]
    seen = set()
    unique = []
    for ev in reversed(board_safe(rows)):
        topic = (ev.get("title") or "").casefold()
        if "игротек" in topic:
            topic = "игротека"
        key = (ev.get("source"), ev.get("date"), ev.get("date_end"), ev.get("time"), ev.get("place"), topic)
        if key not in seen:
            seen.add(key)
            unique.append(ev)
    return list(reversed(unique))


def free_roundup_text(rows: list, *, today: str | None = None) -> str:
    """Upcoming free events through the end of the current local week."""
    out = ["🆓 <b>Бесплатно на этой неделе</b>", ""]
    today = today or digest_days()[0]
    by_day: dict[str, list] = {}
    for ev in rows:
        day = ev.get("date") or ""
        if day < today and (ev.get("date_end") or "") < today:
            continue
        by_day.setdefault(day if day >= today else "", []).append(ev)
    if not by_day:
        out.append("Пока бесплатных событий в очереди нет — загляни позже.")
        return "\n".join(out) + _submit_cta() + footer()
    for day in sorted(by_day):
        out.append(f"<b>{html.escape(human_date(day)) if day else 'Уже идут'}</b>")
        for ev in by_day[day]:
            line = _daily_event_line({**ev, "_show_place": True}, today)
            if ev.get("place"):
                line += f" — {html.escape(ev['place'].split(',')[0])}"
            if needs_signup(ev):
                line += " · по записи"
            if re.search(r"\bдонат\w*", f"{ev.get('price') or ''} {ev.get('reg_info') or ''}", re.I):
                line += " · донат"
            out.append(line)
        out.append("")
    out.append("Сохрани, чтобы не потерять 📌")
    return "\n".join(out).rstrip() + _submit_cta() + footer()


def _ics_escape(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def build_ics(ev: dict) -> bytes:
    """Generate a standards-compliant .ics calendar invite (RFC 5545) for one event."""
    d_str = ev.get("date")
    t_str = ev.get("time")
    tz = timezone(timedelta(hours=TZ_OFFSET_HOURS))
    now_utc = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    uid = f"event-{ev.get('id', 0)}@niche-kld.ru"
    title = _ics_escape(ev.get("headline") or ev.get("title") or "Событие")
    place = _ics_escape(ev.get("place") or "")
    desc_parts = [ev.get("body") or ev.get("summary") or ""]
    link = _digest_link(ev)
    if link:
        desc_parts.append(f"Подробнее: {link}")
    desc = _ics_escape("\n\n".join(p for p in desc_parts if p))

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Nishevy Kaliningrad//kld-events//RU",
        "CALSCALE:GREGORIAN",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{now_utc}",
        f"SUMMARY:{title}",
    ]
    if (d_str and t_str and ev.get("date_end") in (None, "", d_str)
            and re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", t_str.strip())):
        hh, mm = (int(x) for x in t_str.strip().split(":", 1))
        local_dt = datetime.fromisoformat(d_str).replace(hour=hh, minute=mm, second=0, tzinfo=tz)
        start_utc = local_dt.astimezone(timezone.utc)
        end_utc = start_utc + timedelta(hours=2)
        lines.append(f"DTSTART:{start_utc.strftime('%Y%m%dT%H%M%SZ')}")
        lines.append(f"DTEND:{end_utc.strftime('%Y%m%dT%H%M%SZ')}")
    elif d_str:
        d1 = _date.fromisoformat(d_str)
        d2 = _date.fromisoformat(ev["date_end"]) + timedelta(days=1) if ev.get("date_end") else d1 + timedelta(days=1)
        lines.append(f"DTSTART;VALUE=DATE:{d1.strftime('%Y%m%d')}")
        lines.append(f"DTEND;VALUE=DATE:{d2.strftime('%Y%m%d')}")
    if place:
        lines.append(f"LOCATION:{place}")
    if desc:
        lines.append(f"DESCRIPTION:{desc}")
    if link:
        lines.append(f"URL:{link}")
    lines.extend(["END:VEVENT", "END:VCALENDAR", ""])
    return "\r\n".join(lines).encode("utf-8")


def day_rows(day, now):
    import scheduling
    return [ev for ev in board_safe(db.full_plan_for_date(day))
            if not editorial.timed(ev) or not scheduling.has_ended(ev, now)]


def digest_text(title_limit: int | None = None, per_day_limit: int | None = None) -> str:
    days = digest_days()
    by_day: dict[str, list] = {day: [] for day in days}
    counts = {}
    if per_day_limit:
        now = datetime.now(timezone.utc)
        for day in days:
            plan = day_rows(day, now)
            counts[day] = len(plan)
            # Ongoing exhibitions count every day but take a preview slot only once.
            by_day[day] = [ev for ev in plan if day == days[0] or ev["date"] == day]
        rows = [ev for group in by_day.values() for ev in group]
    else:
        rows = board_safe(db.upcoming(limit=500, days=len(days) - 1, start_date=days[0]))
        for ev in rows:
            by_day[max(days[0], ev["date"])].append(ev)
    db.load_board_post_ids(rows)

    out = [f"📅 <b>Афиша недели · {human_range(days[0], days[-1], None)}</b>"]
    if PUBLIC_MAP:
        out.append(f'🗺 <a href="{html.escape(PUBLIC_MAP)}"><b>Открыть афишу на карте</b></a>')
    for day, events in by_day.items():
        out.extend(("", f"<b>{html.escape(human_date(day).capitalize())}</b>"))
        if not events and not counts.get(day):
            out.append("Пока нет анонсов.")
            continue
        selected = editorial.picks(events, per_day_limit, balance_hours=True) if per_day_limit else events
        previous = -1
        for ev in sorted(selected,key=_order):
            kind = _section(ev)
            if kind==1 and previous!=1:
                out.append("<i>Время уточняется</i>")
            previous = kind
            emoji = CATEGORY_EMOJI.get(ev["category"], "🔹") if title_limit is None else ""
            t = ev.get("time") if kind==0 else "•"
            label = programme.label(ev,editorial.title(ev))
            if title_limit is not None and len(label) > title_limit:
                label = short_title(ev)
            if title_limit is not None and len(label) > title_limit:
                shortened = label[:title_limit - 1]
                words = shortened.rsplit(" ", 1)
                if len(words) == 2 and len(words[0]) >= title_limit // 2:
                    shortened = words[0]
                label = shortened.rstrip() + "…"
            title = html.escape(label)
            link = _digest_link(ev)
            if link:
                title = f'<a href="{html.escape(link)}">{title}</a>'
            end = ev.get("date_end")
            if end and end != ev["date"]:
                try:
                    de = _date.fromisoformat(end)
                    title += f" (до {de.day:02d}.{de.month:02d})"
                    t = "⏳"
                except ValueError:
                    pass
            out.append(" ".join(part for part in (emoji, t, title) if part))
        if per_day_limit is not None:
            username = db.get_meta("public_bot_username")
            if username:
                out.append(f'<a href="https://t.me/{username}?start=day_{day.replace("-", "")}">Все события дня ({counts[day]}) →</a>')
            elif len(events) > per_day_limit:
                out.append(f"Ещё {len(events) - per_day_limit} в полной афише бота (/week).")

    return "\n".join(out) + _submit_cta() + footer()
