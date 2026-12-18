"""Aggregate channel analytics. No subscriber names, IDs or raw searches."""
import html
import re
from datetime import datetime, timedelta, timezone

from telethon.tl.functions.channels import GetFullChannelRequest

import post_humor
import config
import db


def init():
    post_humor.init()
    with db.closing(db._conn()) as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS channel_metrics (
            kind TEXT, label TEXT, stamp INTEGER, value INTEGER,
            PRIMARY KEY(kind,label,stamp)
        );
        CREATE TABLE IF NOT EXISTS post_metrics (
            event_id INTEGER, age INTEGER, views INTEGER, shares INTEGER, reactions INTEGER,
            PRIMARY KEY(event_id,age)
        );
        """)


def track(kind, label=""):
    try:
        with db.closing(db._conn()) as conn, conn:
            conn.execute("""INSERT INTO channel_metrics VALUES (?,?,unixepoch(),1)
                ON CONFLICT(kind,label,stamp) DO UPDATE SET value=value+1""", (kind,label))
    except Exception as exc:
        print("[metrics]", type(exc).__name__)


def search_miss(query):
    if re.fullmatch(r"[а-яёa-z -]{2,55}", query, re.I):
        track("miss", " ".join(query.lower().split()))
    else:
        track("miss", "прочие запросы")


async def snapshot(client, now):
    channel = config.PUBLISH_CHANNEL
    full = await client(GetFullChannelRequest(channel))
    counts = full.full_chat.participants_count
    with db.closing(db._conn()) as conn, conn:
        if counts is not None:
            conn.execute("INSERT OR REPLACE INTO channel_metrics VALUES ('members','',?,?)",
                         (int(now.timestamp()), counts))
        conn.execute("DELETE FROM channel_metrics WHERE stamp < unixepoch()-35*86400")
    async for entry in client.iter_admin_log(channel, join=True, leave=True, invite=True):
        if now - entry.date > timedelta(days=2):
            break
        kind = type(entry.action).__name__
        if "ParticipantJoin" in kind or kind.endswith("ParticipantInvite"):
            action = "join"
        elif kind.endswith("ParticipantLeave"):
            action = "leave"
        else:
            continue
        with db.closing(db._conn()) as conn, conn:
            conn.execute("INSERT OR IGNORE INTO channel_metrics VALUES (?,?,?,1)",
                         (action, str(entry.id), int(entry.date.timestamp())))
    with db.closing(db._conn()) as conn:
        events = conn.execute("""SELECT id,post_msg_id,posted_at FROM events
            WHERE posted_at IS NOT NULL AND post_msg_id IS NOT NULL AND status='posted'
            AND datetime(posted_at)>=datetime('now','-7 days')""").fetchall()
    if not events:
        return
    messages = await client.get_messages(channel, ids=[e["post_msg_id"] for e in events])
    with db.closing(db._conn()) as conn, conn:
        for ev, msg in zip(events, messages):
            if not msg or msg.views is None:
                continue
            hours = (now - msg.date).total_seconds() / 3600
            reactions = sum(item.count for item in msg.reactions.results) if msg.reactions else 0
            try:
                post_humor.observe(conn, ev, msg, hours)
            except Exception as err:
                print("[humor] metrics", type(err).__name__)
            for age in (0, 24, 48):
                if age and not age <= hours < age + 1:
                    continue
                conn.execute("INSERT OR REPLACE INTO post_metrics VALUES (?,?,?,?,?)",
                             (ev["id"], age, msg.views, msg.forwards or 0, reactions))


def report():
    with db.closing(db._conn()) as conn:
        def rows(sql):
            return conn.execute(sql).fetchall()
        def summary(sql):
            return ", ".join(f"{html.escape(str(r[0])[:55])} ({r[1]})" for r in rows(sql)) or "пока нет данных"
        totals = dict(rows("""SELECT kind,sum(value) FROM channel_metrics
            WHERE stamp>=unixepoch()-604800 GROUP BY kind"""))
        members = rows("SELECT value FROM channel_metrics WHERE kind='members' ORDER BY stamp DESC LIMIT 1")
        lines = ["📊 <b>Последние 7 дней · по накопленным данным</b>",
                 f"Подписчики: {members[0][0] if members else '—'} · пришли {totals.get('join',0)} · ушли {totals.get('leave',0)}",
                 f"Запусков через /start: {totals.get('start',0)}"]
        window = " FROM post_metrics m JOIN events e ON e.id=m.event_id WHERE datetime(e.posted_at)>=datetime('now','-7 days')"
        for age, views, count, shares, reactions in rows("SELECT age,round(avg(m.views),1),count(*),sum(m.shares),sum(m.reactions)" + window + " GROUP BY age"):
            if age:
                lines.append(f"Через {age} ч: {views} просмотров в среднем ({count} постов)")
            else:
                lines.append(f"Анонсы: {count} · пересылки {shares} · реакции {reactions}")
        for key, name in (("category","Категории"), ("source","Источники")):
            lines.append(name+" по средним просмотрам за 24 ч: "+summary(
                f"SELECT e.{key},round(avg(m.views),1)" + window +
                f" AND age=24 GROUP BY e.{key} ORDER BY 2 DESC LIMIT 4"))
        lines.append("Источники по числу поступивших событий: "+summary(
            "SELECT source,count(*) FROM events WHERE datetime(created_at)>=datetime('now','-7 days') GROUP BY source ORDER BY 2 DESC LIMIT 5"))
        lines.append("Напоминания: "+summary("""SELECT e.title,count(*) FROM reminders r JOIN events e ON e.id=r.event_id
            WHERE datetime(r.created_at)>=datetime('now','-7 days') GROUP BY e.id ORDER BY 2 DESC LIMIT 4"""))
        lines.append("Поиск без результатов: "+summary("""SELECT label,sum(value) FROM channel_metrics
            WHERE kind='miss' AND stamp>=unixepoch()-604800 GROUP BY label ORDER BY 2 DESC LIMIT 5"""))
        lines.append("Замеры за 24 и 48 ч учитывают только дожившие до них анонсы.")
        return "\n".join(lines)
