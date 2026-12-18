"""Conservative evidence matching for missing starts. Never infer a slot from venue habits."""
import asyncio
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import html
import re
from urllib.parse import urlsplit, parse_qs

import aiohttp
import db
import scheduling

MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
CLOCK = r"(?:[01]\d|2[0-3]):[0-5]\d"
GAME = r"https://kgd\.quizplease\.ru/game/[0-9a-f-]{36}"
PLAY = r"https://actop\.us/performances/[a-z0-9-]+/?"


def plain(s):
    return " ".join(re.findall(r"[а-яa-z0-9]+",(s or "").lower().replace("ё","е")))


def online_release(ev):
    raw = ev.get("raw_text") or ""
    return (not ev.get("time") and bool(re.search(r"вылож\w* в сеть.{0,30}фильм|фильм\w* выйдет онлайн", raw, re.I))
            and not re.search(r"очный показ|приглаша\w* на показ|вход[ :]+(?:свободный|\d+)",raw,re.I))


def movie(ev):
    if ev.get("source") != "kinokloob":
        return ""
    text = (ev.get("raw_text") or "").lstrip()
    if ev.get("time"):
        match = re.match(r'[«"]([^»"\n]+)[»"]\s*\((\d{4})\)',text)
        if match:
            return match[1]
    match = re.search(r"Киноклуб:\s*(.+?)\s*\(\d{4}\)",ev.get("title") or "",re.I)
    return match[1].strip('«»"') if match else ""


def distinct(rows):
    def screening(e):
        return e.get("date"),plain(movie(e))
    films = {screening(e) for e in rows if e.get("time") and movie(e) and not (e.get("title") or "").startswith("Киноклуб:")}
    return [e for e in rows if not (e.get("title") or "").startswith("Киноклуб:") or screening(e) not in films]


def label(ev, original):
    film = movie(ev)
    if film and not ev.get("headline"):
        return "Киноклуб · «"+film+"»"
    return (original.replace("в баре Краны и Стаканы", "в баре «Краны и Стаканы»")
            .replace(" в Коммуналка", " в «Коммуналке»")
            .replace(" в клубе Локация", " в клубе «Локация»")
            .replace("Мастер-класс Школа покраса", "Мастер-класс «Школа покраса»")
            .replace("в арт-пространстве Сигнал", "в «Сигнале»")
            .replace("в пространстве Ворота", "в пространстве «Ворота»")
            .replace("Гигантские фонари зажглись в", "Гигантские фонари в")
            .replace("в ТЦ Мега Центр", "в ТЦ «Мега Центр»")
            .replace("о «Анне Карениной»","об «Анне Карениной»")
            .replace(" в ул. В. Гюго"," на улице Гюго")
            .replace(" в Кафедральный собор"," в Кафедральном соборе")
            .replace(" в Башня"," в «Башне»")
            .replace(" в Ленинский 18к1"," на Ленинском, 18к1")
            .replace(" в арт пространство"," в арт-пространстве")
            .replace(" в Августа"," в «Августе»")
            .replace(" в БЦ Панорама"," в БЦ «Панорама»")
            .replace(" в пространстве Сигнал"," в пространстве «Сигнал»"))


def source_clock(ev, text):
    """Match one exact event title, one explicit date and one start in a dedicated announcement."""
    d = date.fromisoformat(ev["date"])
    name = movie(ev)
    if name:
        year = re.search(r"\((\d{4})\)",ev.get("title") or "")
        if year and year[0] not in text.splitlines()[0]:
            return
        if not re.match(r'[«"]'+re.escape(name)+r'[»"]\s*\(\d{4}\)',text.strip(),re.I):
            return
        if not re.search(r"Ленинский.{0,15}18\s*к\s*1",text,re.I):
            return
    else:
        title = plain(ev.get("title"))
        place = plain(ev.get("place"))
        if place in {"калининград","калининградская область"} or len(title)<16 or len(place)<5 or title not in plain(text) or place not in plain(text):
            return
    dates = re.findall(r"(?<!\d)(\d{1,2})[. ](\d{2}|"+"|".join(MONTHS)+r")(?:[. ](\d{4}|\d{2})(?![:\d]))?\b",text,re.I)
    if len(dates)!=1:
        return
    dd,mm,yy=dates[0]
    if int(dd)!=d.day or mm.lower() not in {f"{d.month:02}",MONTHS[d.month-1]} or (yy and yy not in {str(d.year),str(d.year)[2:]}):
        return
    times = re.findall(r"(?<!\d)("+CLOCK+r")(?!\d)",text)
    if len(times)==1 and not re.search(r"отмен|перенос|перенес|регистраци[яи] до|сбор гостей|открытие дверей",text,re.I):
        return times[0]


def quiz_link(ev,msg):
    """A digest has different inline links for each day, even for the same venue."""
    from telethon.helpers import add_surrogate
    day = date.fromisoformat(ev["date"])
    text = add_surrogate(msg.raw_text or "")
    found = []
    for ent in msg.entities or ():
        url = getattr(ent,"url","")
        if not re.fullmatch(GAME+r"|https://clck\.ru/[A-Za-z0-9]+",url):
            continue
        lines = text[:ent.offset].rstrip(" [\n\t").splitlines()
        if not lines:
            continue
        heading = lines[-1]
        if (re.search(rf"(?<!\d)0?{day.day} {MONTHS[day.month-1]}\b",heading,re.I)
                and plain(ev["place"]) in plain(heading)):
            found.append(url)
    return found[0] if len(found)==1 else None


async def page(session,url):
    if re.fullmatch(r"https://clck\.ru/[A-Za-z0-9]+",url):
        async with session.get(url,allow_redirects=False) as response:
            dest = response.headers.get("Location","")
            if dest.startswith("https://sba.yandex.ru/redirect?"):
                dest = parse_qs(urlsplit(dest).query).get("url",[""])[0]
            if not re.fullmatch(GAME,dest):
                return "", ""
            url=dest
    if not re.fullmatch(GAME+"|"+PLAY,url):
        return "", ""
    async with session.get(url,allow_redirects=False) as response:
        if response.status!=200 or response.content_type!="text/html":
            return "", ""
        buf=bytearray()
        async for part in response.content.iter_chunked(65536):
            buf.extend(part)
            if len(buf)>1500000:
                return "", ""
        return url,buf.decode("utf8","replace")


def site_clock(ev,url,source):
    day=ev["date"]
    if re.fullmatch(GAME,url) and ev.get("source")=="quizplease_kenig":
        visible=plain(html.unescape(re.sub(r"<[^>]*>"," ",source.split("</main>")[0])))
        place=plain(ev["place"])
        if not place or place not in visible or not re.search("квиз",ev.get("title") or "",re.I):
            return
        starts=set(re.findall(r'<time\b[^>]*datetime="('+day+'T'+CLOCK+r')"',source))
        if len(starts)==1:
            return starts.pop()[-5:]
    if re.fullmatch(PLAY,url) and "опус" in plain(ev["place"]):
        name=plain(ev.get("title")).removeprefix("спектакль ").split(" в театре")[0]
        if len(name)<7 or name not in plain(source[:12000]):
            return
        starts=set(re.findall(r'"starts_at":"'+day+'T('+CLOCK+r'):00\+02:00"',source.replace("\\","")))
        if len(starts)==1:
            return starts.pop()


def save(ev,clock,evidence,game=False):
    if not clock or not re.fullmatch(CLOCK,clock):
        return False
    with closing(db._conn()) as conn, conn:
        changed=conn.execute("""UPDATE events SET time=?, qa_checked=0,
            url=CASE WHEN ? THEN ? ELSE url END
            WHERE id=? AND date=? AND title IS ? AND place IS ? AND source_url IS ?
            AND coalesce(time,'')='' AND status='pending' AND coalesce(nullif(date_end,''),date)=date""",
            (clock,game,evidence,ev["id"],ev["date"],ev["title"],ev["place"],ev["source_url"])).rowcount
    if changed:
        db.set_meta("clock_evidence:"+str(ev["id"]),evidence)
    return bool(changed)


async def fill(client, *, preview=False):
    import render
    rows = render.board_safe(db.upcoming(limit=500,days=6))
    groups=defaultdict(list)
    for ev in rows:
        src=ev.get("source") or ""
        if (not ev.get("time") and ev.get("date_end") in (None,"",ev["date"]) and ev["status"]=="pending"
                and re.fullmatch("[a-zA-Z][a-zA-Z0-9_]{3,31}",src)
                and re.fullmatch(r"https://t\.me/"+src+r"/\d+",ev.get("source_url") or "")):
            groups[src].append(ev)
    results=[]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=9)) as session:
        for src,items in groups.items():
            try:
                recent=await client.get_messages(src,limit=24)
                for ev in items:
                    matches={}
                    for msg in recent:
                        if msg.raw_text and not msg.fwd_from:
                            clock=source_clock(ev,msg.raw_text)
                            if clock:
                                matches[clock]=f"https://t.me/{src}/{msg.id}"
                    url=ev.get("url") or ""
                    if src=="quizplease_kenig":
                        mid=int(ev["source_url"].rsplit("/",1)[1])
                        original=next((m for m in recent if m.id==mid),None) or await client.get_messages(src,ids=mid)
                        if original:
                            url=quiz_link(ev,original) or ""
                    if url and (src=="quizplease_kenig" or re.fullmatch(PLAY,url)):
                        direct,source=await page(session,url)
                        clock=site_clock(ev,direct,source)
                        if clock:
                            matches[clock]=direct
                    if len(matches)==1:
                        clock,evidence=next(iter(matches.items()))
                        if preview or save(ev,clock,evidence,bool(re.fullmatch(GAME,evidence))):
                            results.append((ev["id"],clock,evidence))
            except Exception as exc:
                print("[programme]",src,type(exc).__name__)
                if getattr(exc,"seconds",0):
                    break
            await asyncio.sleep(.45)
    return results

