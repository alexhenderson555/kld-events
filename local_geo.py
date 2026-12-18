"""Offline address resolver. House data © OpenStreetMap contributors (ODbL).
Source https://download.geofabrik.de/russia/kaliningrad.html
"""
from functools import lru_cache
from pathlib import Path
import gzip
import json
import re
import venues

BASE = Path(__file__).parent
CITY = "калининград"


def exact_venue(place):
    label = place.split(",")[0].strip().casefold()
    if not label:
        return None
    return next((v for v in venues._load() if label in v["names"]), None)


def clean(text):
    return " ".join(re.sub('[^а-яa-z0-9]+',' ',text.lower().replace("ё","е")).split())


def number(text):
    return re.sub(r"\s+", "", text.lower().replace("корпус","к").replace("корп.","к").replace("–","-").replace("—","-"))


KINDS = {"ул":"улица","пр":"проспект","просп":"проспект","пр-т":"проспект","пр-кт":"проспект",
         "наб":"набережная","пл":"площадь","пер":"переулок","бульв":"бульвар","ш":"шоссе"}
TYPES = set(KINDS.values()) | {"проезд","аллея","вал"}
TYPE_RE = re.compile(r"\b("+"|".join(sorted(TYPES|set(KINDS),key=len,reverse=True))+r")\b\.?")


@lru_cache(maxsize=50000)
def street(text):
    text = text.lower().strip(" ,.")
    text = re.sub(r"^ул\.?\s+(?=московский проспект)", "",text)
    parts = TYPE_RE.findall(text)
    typ = KINDS.get(parts[0],parts[0]) if parts else ""
    label = clean(TYPE_RE.sub(" ",text))
    label = {"леонова":"космонавта леонова","галицкого":"генерала галицкого",
             "озерова":"генерал лейтенанта озерова","ген лейт озерова":"генерал лейтенанта озерова",
             "баранова":"профессора баранова","grekova":"грекова"}.get(label,label)
    return typ,label


@lru_cache(maxsize=1)
def registry():
    records = {}
    for line in (BASE/"map_places.tsv").read_text(encoding="utf-8-sig").splitlines():
        if not line or line.startswith("#"):
            continue
        labels, point, address = line.split("\t")
        for label in labels.split("|"):
            records[clean(label)] = (*map(float,point.split()),address)
    return records


@lru_cache(maxsize=1)
def index():
    # Keep city and street type, even if a neighbouring village has a homonym.
    cities, table = set(), {}
    with gzip.open(BASE/"kgd-region.json.gz","rt",encoding="utf8") as f:
        for town, road, num, lat, lon in json.load(f):
            city = clean(town) if town else ""
            if city in ("калиининград","г калининград"):
                city = CITY
            if not city:
                if not (54.659<lat<54.769 and 20.385<lon<20.575):
                    continue
                city = CITY
            cities.add(city)
            typ,name = street(road)
            if not name:
                continue
            k = (city,name,number(num))
            table.setdefault(k,{}).setdefault(typ,[]).append((bool(town),lat,lon))
    return cities,table


ADDRESS = re.compile(r"(?:^|[,;(])\s*([^,;()]{2,64}?)\s*(?:,\s*|\s+)(?:д(?:ом)?\.?\s*)?(\d+(?:[/–—-]\d+)?(?:\s*(?:к(?:орп(?:ус)?\.?)?\s*\d+|[а-я]\b))?)(?=\s|[,;.)]|$)", re.I)


def address_point(text):
    cities,table = index()
    city = CITY
    for part in text.split(","):
        loc = re.sub(r"^(?:г|город|пос|поселок|село|п)\s+","",clean(part))
        if loc in cities:
            city = loc
        elif re.match(r"^(?:г\.|пос\.|поселок |посёлок |город )",part.strip(),re.I):
            return
    matches = set()
    for m in ADDRESS.finditer(text):
        typ,name = street(m[1])
        choices = table.get((city,name,number(m[2])),{})
        if not typ and len(choices)==1:
            typ = next(iter(choices))
        pts = choices.get(typ,[])
        if any(p[0] for p in pts):
            pts = [p for p in pts if p[0]]
        if not pts:
            continue
        lat,lon = pts[0][1:]
        if any(abs(y-lat)>.0009 or abs(x-lon)>.0015 for _,y,x in pts):
            return
        matches.add((lat,lon))
    if len(matches)==1:
        return (*matches.pop(),text)


@lru_cache(maxsize=4000)
def resolve(place):
    if not place or re.search(r"\bонлайн\b",place,re.I):
        return
    known = registry().get(clean(place))
    if known:
        return known
    if re.search(r"\d",place):
        if re.search(r"\b(?:пос\.|деревня|село|поселок|посёлок|[а-я]+ский район|[а-я]+ский округ)\s",place,re.I) and not any(
                clean(part).removeprefix("пос ") in index()[0] for part in place.split(",") if part.strip()):
            return None
        return address_point(place)
    record = exact_venue(place)
    if record and record.get("address") and "," not in place:
        return address_point(record["address"])


def locate(place):
    result = resolve(place)
    return result[:2] if result else None



def event_point(ev):
    place = ev.get("place") or ""
    # https://t.me/improkruzhok/166. The venue changes from one session to another.
    if (ev.get("source_url") == "https://t.me/kulturnaya_chaika/8894"
            and ev.get("date") == "2026-12-21" and ev.get("time") == "19:00"
            and clean(place) == "калининград" and "импровизац" in clean(ev.get("title") or "")):
        return resolve("Гаражная 2")
    if clean(place) == "пос рожково" and "осетрин" in clean(ev.get("title") or ""):
        return resolve("Осетровая ферма, пос. Рожково")
    return resolve(place)


def warning(ev):
    if ev.get("source_url")=="https://t.me/meowafisha/9346" and "парковка" in clean(ev.get("place") or ""):
        return "Метка показывает парковку. Точное место сбора на ней уточните у организатора."
    if (ev.get("source_url")=="https://t.me/kulturnaya_chaika/8820" and
            "русский центр искусства" in clean(ev.get("place") or "")):
        return "На Яндекс Картах площадка временно закрыта. Уточните проведение у организатора."
    return ""


def refresh():
    """Re-evaluate all live dates, including old 'none' failures; compare place on write."""
    import db
    from contextlib import closing
    changes = []
    for ev in db.upcoming(limit=5000, days=180):
        point = event_point(ev)
        if not point:
            continue
        coords = tuple(map(str,point[:2]))
        if coords != (ev.get("lat"), ev.get("lon")):
            changes.append((*coords,ev["id"],ev["place"]))
    if changes:
        with closing(db._conn()) as conn, conn:
            conn.executemany("UPDATE events SET lat=?,lon=? WHERE id=? AND place=? AND status IN ('posted','pending','scheduled')", changes)
    return len(changes)

