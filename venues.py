"""
Venue registry: place name -> its own TG channel / Instagram.

Auto-guessing a venue's channel from its name is unreliable (searching
"Терапия" finds a clinic). So links come from two trustworthy places instead:
  1. this curated registry (venues.json — you fill it once, discover.py helps);
  2. a handle the announcement itself contains (extracted by the normalizer).

Matching is by normalized substring + aliases, so "Бар советов, ул. …" still
matches the "бар советов" entry.
"""

import json
import re

from config import VENUES_FILE

_cache: list | None = None


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower()).strip()


def _load() -> list:
    global _cache
    if _cache is None:
        if VENUES_FILE.exists():
            raw = json.loads(VENUES_FILE.read_text(encoding="utf-8"))
        else:
            raw = {}
        _cache = []
        for name, v in raw.items():
            names = [_norm(name)] + [_norm(a) for a in v.get("aliases", [])]
            _cache.append({"canonical": name, "names": names, "tg": v.get("tg"),
                           "instagram": v.get("instagram"), "maps": v.get("maps"),
                           "address": v.get("address"),
                           "fixed_address": v.get("fixed_address", False),
                           "lat": v.get("lat"), "lon": v.get("lon")})
    return _cache


def lookup(place: str | None) -> dict | None:
    """Return {tg, instagram, maps, canonical, address, lat, lon} for a place, or None if
    not in the registry. `canonical` is the registry's own clean name — use it
    (not the raw extracted place text) for any search-based fallback, since the
    extracted text can be junk (e.g. a source channel handle mistaken for the
    venue name when the announcement itself never names the place). `address`
    (when curated) is the real street address — a Geocoder API resolves a bare
    business name to just the city center, so geocoding needs the address, not
    the name, to pinpoint a venue precisely."""
    if not place:
        return None
    p = _norm(place)
    for v in _load():
        if any(n and n in p for n in v["names"]):
            return {"tg": v.get("tg"), "instagram": v.get("instagram"),
                    "maps": v.get("maps"), "canonical": v.get("canonical"),
                    "address": v.get("address"),
                    "lat": v.get("lat"), "lon": v.get("lon")}
    return None


def lookup_by_source(source: str | None) -> dict | None:
    """Reverse lookup by source channel handle (e.g. "tretyakovka_kaliningrad")
    — for when place text names a bare room/section with nothing tying it to
    the venue by name (lookup() above can't match "Кинозал" to anything), but
    the SOURCE is that venue's own channel. Same return shape as lookup()."""
    if not source:
        return None
    handle = source.lstrip("@").lower()
    for v in _load():
        tg = (v.get("tg") or "").lstrip("@").lower()
        if tg and tg == handle:
            return {"tg": v.get("tg"), "instagram": v.get("instagram"),
                    "maps": v.get("maps"), "canonical": v.get("canonical"),
                    "address": v.get("address"), "fixed_address": v["fixed_address"]}
    return None


def place_with_fixed_address(source: str | None, place: str | None) -> str | None:
    """Use a curated default only for missing or generic venue names."""
    venue = lookup_by_source(source)
    if venue and venue["fixed_address"] and venue["address"]:
        canonical = _norm(venue["canonical"])
        if _norm(place).lstrip("@") in ("", "киноклуб", "кинозал", canonical, (source or "").lower().lstrip("@")):
            return f"{venue['canonical']}, {venue['address']}"
    return place


def confirms_place(raw_text: str | None, place: str | None) -> bool:
    def address_key(value):
        value = re.sub(r"\b(?:киноклуб|проспект|просп|ул|улица)\b", " ", _norm(value))
        return " ".join(re.findall(r"\w+", value))

    # A house number keeps a bare venue name from counting as address evidence.
    place = place or ""
    venue = lookup(place)
    if venue and place.startswith(venue["canonical"] + ", "):
        place = place[len(venue["canonical"]) + 2:]
    address = address_key(place)
    return bool(re.search(r"\d", address) and f" {address} " in f" {address_key(raw_text)} ")


def handle_to_url(h: str | None) -> str | None:
    """Normalize @handle / t.me/... / instagram.com/... into a full URL."""
    if not h:
        return None
    h = h.strip()
    if h.startswith("http://") or h.startswith("https://"):
        return h
    if h.startswith("@"):
        return f"https://t.me/{h[1:]}"
    if "instagram.com" in h or "t.me" in h:
        return f"https://{h}"
    return f"https://t.me/{h}"  # bare word -> assume a TG username
