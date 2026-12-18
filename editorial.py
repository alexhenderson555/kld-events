"""Editorial selection shared by channel, previews and private boards."""
import re
from datetime import timedelta

import config
import db
import scheduling


def title(ev):
    name = ev.get("headline") or ev.get("title") or "Событие"
    return name.replace("в Третьяковка Калининград", "в Третьяковке").replace("в Третьяковке Калининград", "в Третьяковке")


def bias(ev):
    name = f"{title(ev)} {ev.get('title') or ''}".lower()
    category = ev.get("category")
    if category in {"детское", "нетворкинг"} or (ev.get("source") or "").lower() in {"deti39", "kuda_dety39"} or re.search(
        r"детск|для детей|для малышей|бизнес|предпринимател|акселератор|корпоратив|для родителей", name
    ):
        return -0.26
    prices = re.findall(r"(\d[\d \u00a0]*)\s*(?:₽|руб)", ev.get("price") or "")
    if prices and min(int("".join(p.split())) for p in prices) >= 3000:
        return -0.24
    if category in {"настолки", "шахматы", "киноклуб", "разговорный клуб"} or re.search(
        r"квартирник|джем.сейш|камерн|нарды|игротек|киноклуб|акустическ|с обсуждением", name
    ):
        return 0.16
    if category in {"вечеринка/бар", "фестиваль"}:
        return -0.10
    if re.search(r"мастер.класс|лекци", name):
        return 0.06
    return 0


def unique(rows):
    # Multi-day fairs get re-announced with a new start date while still running.
    seen = {}
    for ev in rows:
        day, end = ev.get("date"), ev.get("date_end")
        label = " ".join((ev.get("title") or title(ev)).lower().split())
        place = (ev.get("place") or "").lower()
        key = (day, end, ev.get("time"), place, label)
        if day and end and end > day:
            normalized_place = re.sub(r"[^а-яёa-z0-9]", "", place)
            if normalized_place and len(label) >= 16:
                key = ("run", end, label, normalized_place, ev.get("time"))
            if "ярмарк" in label and ("гюго" in place or "философск" in place) and (
                "сделано в калининграде" in label or "философского моста" in label or "калининградских ремесленников" in label
            ):
                key = (end, "ярмарка на Гюго")
            if re.search(r"гаражк|garazhka", label) and re.search(r"черняховского|центральный рынок", place):
                key = (day, end, "гаражка", ev.get("time"))
        old = seen.get(key)
        if not old or quality(ev) > quality(old):
            seen[key] = ev
    return list(seen.values())


def quality(ev):
    return (bool(ev.get("post_msg_id")), bool(ev.get("time")), bool(ev.get("price")), bool(ev.get("url")))


def timed(ev):
    return bool(ev.get("time")) and ev.get("date_end") in (None, "", ev.get("date"))


def picks(rows, limit, *, balance_hours=False):
    selected = []
    remaining = list(rows)
    venues, categories, periods = set(), set(), set()
    while remaining and len(selected) < limit:
        def priority(ev):
            period = (ev.get("time") or "") >= "17:00"
            value = bias(ev) + 0.12 * bool(ev.get("price")) + 0.08 * bool(ev.get("post_msg_id"))
            value -= 0.45 * (ev.get("source") in venues or ev.get("place") in venues)
            value -= 0.18 * (ev.get("category") in categories)
            if balance_hours:
                value += 0.48 * timed(ev) + 0.35 * (timed(ev) and period not in periods)
            return value
        best = max(remaining, key=priority)
        remaining.remove(best)
        selected.append(best)
        venues.update(filter(None, (best.get("source"), best.get("place"))))
        categories.add(best.get("category"))
        if timed(best):
            periods.add(best["time"] >= "17:00")
    return sorted(selected, key=lambda e: (not timed(e), e.get("date") or "", e.get("time") or ""))


def available(ev, now):
    return (not ev.get("is_grand") and not config.is_solo_banned(ev)
            and not db.board_only_source(ev) and not scheduling.is_personal_gathering(ev)
            and not scheduling.needs_session_review(ev) and scheduling.has_details(ev)
            and not scheduling.reg_deadline_passed(ev, now) and not scheduling.has_ended(ev, now))


TOPICS = {
    "pair": "Свидание до 1000 ₽ · билеты на двоих",
    "solo": "Куда сходить одному",
    "date": "Куда сходить вдвоём",
    "cheap": "Выходные до 500 ₽",
    "meet": "Где познакомиться с людьми",
    "unusual": "Что необычного на этой неделе",
    "after": "Сегодня после работы",
}


def matches(ev, kind, day):
    name = title(ev).lower()
    cat = ev.get("category")
    if bias(ev) < -0.2 or not timed(ev):
        return False
    if kind == "after":
        return ev["date"] == day.isoformat() and ev["time"] >= "18:00"
    if kind == "pair":
        import render
        price = (ev.get("price") or "").strip().lower()
        reg = (ev.get("reg_info") or "").lower()
        exact = re.fullmatch(r"(\d+)\s*(?:₽|руб(?:лей|ля)?\.?)", price)
        source = (ev.get("raw_text") or "").lower()
        if render._PAID_ENTRY_RE.search(reg + " " + source) or re.search(
            r"донат|депозит|заказ|доплат|от\s*\d+\s*(?:₽|руб)|за (?:пару|двоих)", " ".join((reg, price, source))
        ):
            return False
        return matches(ev, "date", day) and (
            (render.confirmed_free(ev) and "донат" not in (ev.get("raw_text") or "").lower())
            or bool(exact and 0 < int(exact[1]) <= 500))
    if kind == "cheap":
        price = (ev.get("price") or "").strip().lower()
        match = re.fullmatch(r"(\d+)\s*(?:₽|руб(?:лей|ля)?\.?)", price)
        import render
        return ev["date"] in render.weekend_dates(day) and (
            (render.confirmed_free(ev) and "донат" not in (str(ev.get("reg_info")) + price).lower())
            or (match and int(match[1]) <= 500 and not render._PAID_ENTRY_RE.search(ev.get("reg_info") or ""))
        )
    if kind == "meet":
        return cat in {"разговорный клуб", "настолки", "шахматы"} or bool(re.search("игротек|знакомств|спиддейтинг", name))
    if kind == "solo":
        return cat in {"киноклуб", "выставка", "экскурсия", "лекция/мастер-класс"} or "лекция" in name
    if kind == "date":
        return cat in {"выставка", "концерт/музыка", "спектакль/шоу", "киноклуб"} or "керамик" in name
    return bias(ev) > 0 and ev["date"] <= (day + timedelta(days=6-day.weekday())).isoformat()
