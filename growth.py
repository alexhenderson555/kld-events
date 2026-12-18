"""Subscriber preferences, private promotion drafts and source suggestions."""
import asyncio
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone, timedelta
import html
import re

from telethon import Button, events, errors
try:
    from telethon.tl.types import KeyboardButtonWebView
except ImportError:
    from telethon.tl.types import KeyboardInlineButton, InlineButtonTypeWebView

    def KeyboardButtonWebView(text, url):
        return KeyboardInlineButton(text, InlineButtonTypeWebView(url))
import config
import db
import editorial
import render
import scheduling
import venues
import local_geo

OFFSET = timedelta(hours=config.TZ_OFFSET_HOURS)
MAP = "https://niche.alhe.me/kld-map/"
LIVE = {"posted", "pending", "scheduled"}


def init():
    with closing(db._conn()) as c, c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS event_interest(
            user_id INTEGER, event_id INTEGER, created INTEGER DEFAULT (unixepoch()),
            PRIMARY KEY(user_id,event_id));
        CREATE INDEX IF NOT EXISTS by_interest_event ON event_interest(event_id);
        """)


def venue(ev):
    place = (ev.get("place") or "").strip()
    known = local_geo.exact_venue(place)
    if known:
        return known["canonical"]
    name = re.sub(r"^калининград,\s*", "", place, flags=re.I).split(",")[0].strip()
    if len(name) < 3 or re.match(r"^(?:ул\b|пр\b|улица|пл\b|онлайн|калининград|область|проспект|пос\b|г\b)", name, re.I):
        return ""
    return name[:70]


def key(name):
    return "_venue:" + " ".join(name.casefold().split())


def recipients(ev):
    users = set(db.get_users_for_category(ev["category"])) if ev.get("category") else set()
    name = venue(ev)
    if name:
        users.update(db.get_users_for_category(key(name)))
    return users


def bonus(ev):
    if not ev.get("id"):
        return 0
    with closing(db._conn()) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='event_interest'").fetchone():
            return 0
        n = c.execute("SELECT count(*) FROM event_interest WHERE event_id=? AND user_id<>?",
                      (ev["id"], config.MOD_CHAT or 0)).fetchone()[0]
    return min(.09, .03*n)


def pool(now):
    today = (now + OFFSET).date().isoformat()
    return [e for e in render.board_safe(db.upcoming(limit=500, days=6, start_date=today))
            if editorial.timed(e) and editorial.available(e, now)
            and not scheduling.too_late_for_autopost(e, now)]


def interests(uid):
    with closing(db._conn()) as c:
        return [dict(r) for r in c.execute("""SELECT e.* FROM event_interest i JOIN events e
            ON i.event_id=e.id WHERE i.user_id=? AND i.created>unixepoch()-7776000""", (uid,))]


def recommendations(uid, rows):
    subs = set(db.get_user_subs(uid))
    liked = interests(uid)
    ids = {e["id"] for e in liked}
    cats = Counter(e["category"] for e in liked)
    places = Counter(venue(e) for e in liked)
    def score(e):
        v, cat = venue(e), e["category"]
        return (3*(cat in subs) + 4*(key(v) in subs) + min(2, cats[cat])
                + (min(2, places[v]) if v else 0) + editorial.bias(e))
    return sorted((e for e in rows if e["id"] not in ids), key=score, reverse=True)[:5]


def toggle(uid, eid):
    with closing(db._conn()) as c, c:
        if c.execute("DELETE FROM event_interest WHERE user_id=? AND event_id=?", (uid,eid)).rowcount:
            return False
        c.execute("INSERT INTO event_interest(user_id,event_id) VALUES (?,?)", (uid,eid))
        return True


def menu():
    return [[Button.inline("Для меня", b"mine"), Button.inline("Хочу пойти", b"saved"),
             Button.inline("Площадки", b"venues:0")],
            [KeyboardButtonWebView("Афиша на карте", MAP)]]


def actions(rows):
    return [[Button.inline("Хочу пойти · " + editorial.title(e)[:30], f"want:{e['id']}".encode())]
            for e in rows[:5]]


def venue_page(uid, page, now):
    names = {}
    for ev in db.upcoming(limit=600, days=30, start_date=(now+OFFSET).date().isoformat()):
        name = venue(ev)
        if name:
            names[key(name)] = name
    subs = {s for s in db.get_user_subs(uid) if s.startswith("_venue:")}
    for s in subs:
        names.setdefault(s, s[7:])
    keys = sorted(names)
    page = min(page, max(0,(len(keys)-1)//8))
    import hashlib
    tokens = {hashlib.sha256(k.encode()).hexdigest()[:16]: k for k in keys}
    items = list(tokens.items())[page*8:page*8+8]
    buttons = [[Button.inline(("✓ " if k in subs else "+ ") + names[k],
                              f"follow:{page}:{token}".encode())] for token,k in items]
    nav = [Button.inline(text, f"venues:{p}".encode()) for text,p in [("←",page-1),("→",page+1)]
           if 0 <= p*8 < len(keys)]
    return tokens, buttons + ([nav] if nav else [])


def drafts(now):
    rows = [e for e in pool(now) if editorial.bias(e) >= 0 and render._digest_link(e)]
    if not rows:
        return []
    date = min(e["date"] for e in rows)
    picks = editorial.picks([e for e in rows if e["date"]==date], 3, balance_hours=True)
    when = render.human_date(date)
    def line(e):
        name = render.short_title(e).strip()
        if len(name)>68 and "» в " in name:
            name = name.split("» в ")[0] + "»"
        if len(name)>68:
            name = name[:67].rsplit(" ",1)[0].rstrip(" —,")+ "…"
        place = venue(e) or e["place"]
        return f"{e['time']}  {name}" + (f" · {place[:24]}" if place.casefold().rstrip("яи") not in name.casefold() else "")
    links = [f"https://t.me/{db.get_meta('public_bot_username') or 'nischevybot'}?start=ref_threads_{date.replace('-', '')}_{i}" for i in range(1,4)]
    listing = "\n".join(map(line,picks))
    first = picks[0]
    body = (first.get("body") or first.get("summary") or "").strip()
    body = re.split(r"(?<=[.!?])\s",body)[0]
    if len(body)>170 or re.search(r"https?://|@\w|сегодня|завтра",body,re.I):
        body = ""
    if not body:
        body = "Кто бы составил компанию?"
    return [f"Калининград · {when}\nКто ещё без планов?\n\n{listing}\n\nОстальная афиша в боте ↓\n{links[0]}",
            f"Калининград · {when}\n\n{line(first)}\n{body}\n\nДругие варианты тут {links[1]}",
            f"Я сделал бота, который собирает афишу Калининграда из местных телеграм-каналов. Вот что нашлось на {date[8:]}.{date[5:7]} 👇\n\n{listing}\n\n{links[2]}"]


async def send_drafts(bot, now, manual=False):
    if not config.MOD_CHAT or int(config.MOD_CHAT) <= 0:
        return
    day = (now + OFFSET).date().isoformat()
    variants = drafts(now)
    if not variants:
        if manual:
            await bot.send_message(config.MOD_CHAT, "Нет подходящих событий для черновика.")
        return
    blocks = []
    for i, text in enumerate(variants,1):
        if len(text)>495:
            head,link = text.rsplit("https://",1)
            text = head[:480-len(link)].rsplit(" ",1)[0]+"…\nhttps://"+link
        blocks.append(f"<b>{i}</b>\n<pre>{html.escape(text)}</pre>")
    await bot.send_message(config.MOD_CHAT, "Черновики для Threads · скопируй нужный вариант\n\n" +
                           "\n\n".join(blocks) + "\nЗапуски бота по ссылкам — /referrals", link_preview=False)
    db.set_meta("threads_sent",day)



def candidates():
    seen = {str(config.source_chat(s)).lower().lstrip("@") for s in config.load_sources()}
    seen.update({"nischevybot","niche_kld","kenigevents","locostandup"})
    found = Counter()
    with closing(db._conn()) as c:
        for r in c.execute("""SELECT DISTINCT raw_text FROM events WHERE
                datetime(created_at)>=datetime('now','-45 days') AND status!='rejected' LIMIT 2000"""):
            found.update(set(re.findall(r"(?:t\.me/|(?<!\w)@)([a-z][a-z0-9_]{4,31})\b",(r[0] or "").lower())))
    for v in venues._load():
        tag = (v.get("tg") or "").lower().split("/")[-1].strip("@")
        if re.fullmatch("[a-z][a-z0-9_]{4,31}",tag):
            found[tag] += 2
    return [s for s,n in found.most_common() if s not in seen and not config.is_blocked_source(s)
            and not s.endswith("bot") and n >= 2]


async def discover(client, now):
    if not client:
        return []
    found = []
    tags = candidates()
    cursor = int(db.get_meta("discovery_cursor") or 0) % max(1,len(tags))
    for tag in (tags[cursor:]+tags[:cursor])[:10]:
        db.set_meta("discovery_cursor",str((int(db.get_meta("discovery_cursor") or 0)+1)%len(tags)))
        try:
            ent = await client.get_entity("@"+tag)
            if not getattr(ent,"broadcast",False) or config.is_blocked_source(ent.title):
                continue
            posts = [m for m in await client.get_messages(ent,limit=15)
                     if m.date > now-timedelta(days=45) and m.raw_text]
            if not re.search(r"калининград|кёниг|зеленоградск|светлогорск",ent.title+" "+" ".join(m.raw_text for m in posts),re.I):
                continue
            hits = [m for m in posts if re.search(r"\b\d{1,2}[:.]\d\d\b",m.raw_text) and
                    re.search("вход|концерт|регистрац|лекци|показ|игротек|встреч|мастер.класс|запис",m.raw_text,re.I)]
            if hits:
                found.append(f"@{tag} · {html.escape(ent.title)} · анонсов в выборке {len(hits)}\nhttps://t.me/{tag}/{hits[0].id}")
        except errors.FloodWaitError as ex:
            db.set_meta("discovery_pause",str(int(now.timestamp())+ex.seconds))
            break
        except (ValueError, errors.RPCError):
            continue
        if len(found)>=5:
            break
        await asyncio.sleep(1)
    return found


def worker(bot, client):
    lock = asyncio.Lock()

    @bot.on(events.CallbackQuery(pattern=rb"^(mine|saved|want:\d+|venues:\d+|follow:\d+:[a-f0-9]+)$"))
    async def personal(event):
        if not event.is_private:
            return
        uid = event.sender_id
        now = datetime.now(timezone.utc)
        kind,*args = event.data.decode().split(":")
        if kind=="want":
            eid = int(args[0])
            ev = db.get(eid)
            if not ev or ev["status"] not in LIVE or scheduling.has_ended(ev,now):
                await event.answer("Событие уже недоступно.")
                return
            saved = toggle(uid,eid)
            await event.answer("Сохранено в «Хочу пойти»" if saved else "Убрано из списка")
            return
        if kind in {"venues","follow"}:
            page = int(args[0])
            tokens, buttons = venue_page(uid,page,now)
            if kind=="follow":
                if args[1] not in tokens:
                    await event.answer("Открой список площадок заново.")
                    return
                active = db.toggle_subscription(uid,tokens[args[1]])
                _,buttons = venue_page(uid,page,now)
                await event.answer("Подписка включена" if active else "Подписка отключена")
            else:
                await event.answer()
            send = event.respond if event.data==b"venues:0" and not (await event.get_message()).raw_text.startswith("Площадки") else event.edit
            await send("Площадки · пришлю сообщение при выходе отдельного анонса. Нажми ещё раз для отписки.", buttons=buttons)
            return
        await event.answer()
        if kind=="mine":
            rows = recommendations(uid,pool(now))
            heading = "Для тебя · учитываю твои темы, площадки и сохранённые события"
        else:
            rows = sorted([e for e in interests(uid) if e["status"] in LIVE and not scheduling.has_ended(e,now)],
                          key=lambda e:(e["date"],e.get("time") or ""))[:10]
            heading = "Хочу пойти · нажми ещё раз, чтобы убрать"
        if not rows:
            await event.respond("Пока пусто. Открой «Сегодня» и нажми «Хочу пойти» у события.")
            return
        db.load_board_post_ids(rows)
        buttons = actions(rows) if kind=="mine" else [[Button.inline("Убрать · "+editorial.title(e)[:30],f"want:{e['id']}".encode())] for e in rows]
        await event.respond("<b>"+heading+"</b>\n\n"+"\n\n".join(
            html.escape(render.human_date(e["date"])+" · "+e["place"][:60])+"\n"+render._daily_event_line(e)
            for e in rows),buttons=buttons,link_preview=False)

    async def deliver(now, manual=None):
        if not config.MOD_CHAT or int(config.MOD_CHAT)<=0 or lock.locked():
            return
        async with lock:
            local = now+OFFSET
            day = local.date().isoformat()
            if manual=="threads" or (not manual and 9<=local.hour<12 and db.get_meta("threads_sent")!=day):
                await send_drafts(bot,now,manual=bool(manual))
            week = local.strftime("%G-W%V")
            if manual=="sources" or (not manual and local.weekday()==1 and local.hour==12 and db.get_meta("suggestions_sent")!=week):
                if int(db.get_meta("discovery_pause") or 0)>now.timestamp():
                    return
                items = await discover(client,now)
                if items or manual:
                    await bot.send_message(config.MOD_CHAT,"Кандидаты в источники · на проверку\n\n"+
                        ("\n\n".join(items) or "В этой выборке новых каналов нет."),link_preview=False)
                db.set_meta("suggestions_sent",week)

    ideas_lock = asyncio.Lock()

    @bot.on(events.NewMessage(pattern=r"^/ideas(?:\s+\w+)?$"))
    async def ideas(event):
        from city_ideas import respond
        await respond(event, config.MOD_CHAT, ideas_lock)

    @bot.on(events.NewMessage(pattern=r"^/(threads|sources_new)$"))
    async def manual(event):
        if event.is_private and event.sender_id==config.MOD_CHAT:
            await deliver(datetime.now(timezone.utc),"threads" if event.raw_text=="/threads" else "sources")

    async def run():
        while True:
            try:
                now = datetime.now(timezone.utc)
                await deliver(now)
                with closing(db._conn()) as c, c:
                    c.execute("DELETE FROM event_interest WHERE created<unixepoch()-7776000")
            except Exception as exc:
                print("[growth]",type(exc).__name__)
            await asyncio.sleep(300)
    return run

