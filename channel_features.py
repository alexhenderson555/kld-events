import asyncio
import html
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

from telethon import Button, errors, events

import channel_metrics
import city_ideas
import config
import db
import editorial
import growth
import render
import scheduling

OFFSET = timedelta(hours=config.TZ_OFFSET_HOURS)


def topic_rows(kind, now):
    day = (now + OFFSET).date()
    pool = render.board_safe(db.upcoming(limit=500, days=6, start_date=day.isoformat()))
    return editorial.picks([ev for ev in pool if editorial.matches(ev, kind, day)
                            and editorial.available(ev, now)
                            and not scheduling.too_late_for_autopost(ev, now)], 5)


def topic_text(kind, rows):
    lines = [f"<b>{editorial.TOPICS[kind]}</b>"]
    db.load_board_post_ids(rows)
    for ev in rows:
        name = html.escape(render.short_title(ev))
        url = render._digest_link(ev)
        if url:
            name = f'<a href="{html.escape(url)}">{name}</a>'
        parts = [render.human_when(ev["date"], ev["time"]), ev["place"].split(",")[0]]
        if ev.get("price"):
            if kind == "pair" and not render.confirmed_free(ev):
                amount = int("".join(c for c in ev["price"] if c.isdigit()))
                parts.append(f"{amount * 2} ₽ за двоих")
            else:
                parts.append(ev["price"])
        if render.needs_signup(ev):
            parts.append("по записи")
        lines.extend(("", name, html.escape(" · ".join(parts))))
    if not rows:
        lines.append("Пока нет подходящих событий. Загляни позже.")
    return "\n".join(lines) + render.footer()


# Index by Monday of the local week, including across New Year.
AUTO_CITY = ("date", "rain", "escape", "history", "local")
ROTATION = (
    ("unusual", "solo", "free", "pick", "weekend", "pair", "city:escape"),
    ("solo", "city:local", "free", "pick", "weekend", "city:date", "meet"),
    ("city:history", "after", "free", "pick", "weekend", "cheap", "solo"),
    ("unusual", "city:rain", "free", "pick", "weekend", "date", "meet"),
    ("solo", "after", "free", "pick", "weekend", "pair", "meet"),
    ("unusual", "solo", "free", "pick", "weekend", "cheap", "date"),
    ("meet", "after", "free", "pick", "weekend", "date", "solo"),
    ("unusual", "solo", "free", "pick", "weekend", "pair", "meet"),
)
SPECIAL = {"free": "last_free_roundup", "pick": "last_weekly_pick", "weekend": "last_weekend_top"}
HOURS = (10, 11, 12, 12, 11, 10, 10)


def plan(day):
    kind = ROTATION[((day - date(2026, 12, 14)).days // 7) % len(ROTATION)][day.weekday()]
    return kind, 15 if kind == "after" else HOURS[day.weekday()]


def reserved(day):
    return (db.get_meta("last_topic_day") == day.isoformat()
            or bool(db.get_meta("section:" + day.isoformat())))


def special_sent(kind, day):
    week = day.strftime("%G-W%V")
    return (db.get_meta(SPECIAL[kind]) == week
            or (kind == "free" and bool(db.get_meta("free-" + week))))


def select_section(kind, now):
    day = (now + OFFSET).date()
    # Never send yesterday's list with just a different headline.
    previous = db.get_meta("topic:" + (day - timedelta(days=1)).isoformat())
    seen = set(previous.split(":", 2)[-1].split(",")) if previous else set()
    choices = [kind]
    if kind == "pair":
        choices.extend(("date", "city:date"))
    if kind not in {"pair", "city:date"}:
        choices.extend(("solo", "date", "meet", "unusual"))
    elif kind == "city:date":
        choices.append("date")
    if day.weekday() < 5:
        choices.append("after")
    for candidate in dict.fromkeys(choices):
        if candidate in SPECIAL:
            continue
        if candidate.startswith("city:"):
            key = candidate[5:]
            if key not in AUTO_CITY:
                continue
            last = db.get_meta("idea_sent:" + key)
            if last or db.get_meta("idea_last_day") == (day - timedelta(days=1)).isoformat():
                continue
            # Auto-post only reviewed copy. Free-form generations stay in private previews.
            return candidate, city_ideas.format_collection(key) + render.footer(), []
        rows = [ev for ev in topic_rows(candidate, now) if str(ev["id"]) not in seen]
        if len(rows) >= 3:
            text = topic_text(candidate, rows)
            if len(text) <= 4000:
                return candidate, text, rows
    return None


async def maybe_topic(bot, local, now):
    current = local.date()
    kind, hour = plan(current)
    day = current.isoformat()
    if not hour <= local.hour < 18 or reserved(current):
        return
    if int(db.get_meta("section_retry_at") or 0) > now.timestamp():
        return
    if kind in SPECIAL and (local.hour < hour + 3 or special_sent(kind, current)):
        return
    if config.DAILY_CAP > 0 and db.count_posted_on_local_day(day, config.TZ_OFFSET_HOURS) >= config.DAILY_CAP:
        return
    choice = select_section(kind, now)
    if not choice:
        return
    actual, text, rows = choice
    claim = "section:" + day
    # Commit before Telegram. If delivery is ambiguous, never retry blindly.
    with closing(db._conn()) as c, c:
        if not c.execute("INSERT OR IGNORE INTO meta(key,value) VALUES (?,?)",
                         (claim, "pending:" + actual)).rowcount:
            return
    try:
        msg = await bot.send_message(config.PUBLISH_CHANNEL, text, link_preview=False, parse_mode="html")
    except errors.FloodWaitError as exc:
        db.set_meta("section_retry_at", str(int(now.timestamp()) + exc.seconds + 1))
        db.del_meta(claim)
        raise
    except Exception:
        print("[section] delivery unconfirmed, check channel manually", day, actual)
        raise
    with closing(db._conn()) as c, c:
        markers = [(claim, f"{msg.id}:{actual}"), ("last_topic_day", day), ("last_post_at", now.isoformat())]
        if rows:
            ids = ",".join(str(ev["id"]) for ev in rows)
            markers.append(("topic:" + day, f"{msg.id}:{actual}:{ids}"))
        else:
            markers.extend([("idea_sent:" + actual[5:], day), ("idea_last_day", day)])
        c.executemany("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", markers)
    print("[section] published", day, actual, msg.id)


async def refresh_topics(bot, now):
    today = (now + OFFSET).date()
    for age in range(8):
        key = "topic:" + (today - timedelta(days=age)).isoformat()
        stored = db.get_meta(key)
        if not stored:
            continue
        mid, kind, event_ids = stored.split(":", 2)
        events = [db.get(int(eid)) for eid in event_ids.split(",")]
        rows = [ev for ev in events if ev and ev.get("status") in ("posted", "pending", "scheduled")
                and editorial.available(ev, now) and editorial.matches(ev, kind, today)
                and not scheduling.too_late_for_autopost(ev, now)]
        if not rows:
            board = render._daily_board_link()
            if not board:
                continue
            text = f'<b>{editorial.TOPICS[kind]}</b>\n\nПодборка завершилась. <a href="{board}">Что есть сегодня →</a>'
        else:
            text = topic_text(kind, rows)
        try:
            await bot.edit_message(config.PUBLISH_CHANNEL, int(mid), text, link_preview=False)
        except errors.MessageNotModifiedError:
            pass
        except errors.MessageIdInvalidError:
            db.del_meta(key)
            continue
        if not rows:
            db.del_meta(key)


async def refresh_free(bot, chunks_html):
    now = datetime.now(timezone.utc)
    ids = db.get_meta((now + OFFSET).strftime("free-%G-W%V"))
    if not ids:
        return
    text = render.free_roundup_text(render.free_roundup_rows(now))
    chunks = chunks_html(text, limit=4090)
    existing = [int(x) for x in ids.split(",")]
    if len(chunks) > len(existing):
        username = db.get_meta("public_bot_username")
        if not username:
            return
        chunks = chunks_html(text, limit=3900, entity_limit=85)[:len(existing)]
        chunks[-1] += f'\n<a href="https://t.me/{username}?start=free">Все бесплатные события →</a>'
    for i, mid in enumerate(existing):
        content = chunks[i] if i < len(chunks) else "Актуальные события — в начале подборки."
        try:
            await bot.edit_message(config.PUBLISH_CHANNEL, mid, content, link_preview=False)
        except (errors.MessageNotModifiedError, errors.MessageIdInvalidError):
            pass


def attach(bot, reader_client):
    @bot.on(events.CallbackQuery(pattern=rb"^topics$"))
    async def on_topics(event):
        if event.is_private:
            await event.answer()
            await event.respond("Что хочется найти?", buttons=[
                [Button.inline(label, f"topic:{kind}".encode())] for kind, label in editorial.TOPICS.items()
            ])

    @bot.on(events.CallbackQuery(pattern=rb"^topic:(solo|date|meet|unusual|after|cheap|pair)$"))
    async def on_topic(event):
        if event.is_private:
            await event.answer()
            kind = event.pattern_match.group(1).decode()
            rows = topic_rows(kind, datetime.now(timezone.utc))
            await event.respond(topic_text(kind, rows), link_preview=False, buttons=growth.actions(rows) or None)

    @bot.on(events.NewMessage(pattern=r"/analytics\b"))
    async def on_analytics(event):
        if event.is_private and str(event.sender_id) == str(config.MOD_CHAT):
            await event.reply(channel_metrics.report(), link_preview=False)

    async def analytics_worker():
        channel_metrics.init()
        while True:
            try:
                now = datetime.now(timezone.utc)
                local = now + OFFSET
                if reader_client:
                    await channel_metrics.snapshot(reader_client, now)
                week = local.strftime("%G-W%V")
                if local.weekday() == 0 and local.hour >= 10 and db.get_meta("metrics_sent") != week:
                    await bot.send_message(config.MOD_CHAT, channel_metrics.report(), link_preview=False)
                    db.set_meta("metrics_sent", week)
            except Exception as exc:
                print("[analytics]", type(exc).__name__)
            await asyncio.sleep(1200)

    return analytics_worker
