"""
Geocoding via Yandex's Geocoder HTTP API — far better coverage for small local
venues in Kaliningrad than free alternatives (OpenStreetMap/Nominatim), which
we verified has both poor coverage (~13% found) and occasional wrong results
for exactly this kind of small-business venue.
"""

import json
import urllib.parse
import urllib.request

from config import YANDEX_GEOCODER_KEY, CITY
import venues

# Kaliningrad oblast's rough bounding box (with margin) — the geocoder
# occasionally mismatches an address to a same-named place elsewhere in Russia
# (e.g. "Парадная наб." got matched to "Набережные Челны" in Tatarstan,
# 1500km away, ignoring the "Калининград" city context entirely). Rejecting
# results outside the region is a cheap, general safety net against exactly
# that kind of wrong-but-confident answer ending up on the map.
LAT_RANGE = (54.2, 55.4)
LON_RANGE = (19.4, 23.2)


def _in_region(lat: float, lon: float) -> bool:
    return LAT_RANGE[0] <= lat <= LAT_RANGE[1] and LON_RANGE[0] <= lon <= LON_RANGE[1]


def query_for(place: str | None) -> str:
    """A GEOCODER resolves ADDRESSES, not business names — a bare venue name
    ("Сигнал", "Сухомятка") falls back to the city center, not the actual
    building. Priority: (1) the registry's curated street address, the most
    precise input we have; (2) the raw extracted place text IF it already
    mentions the registry's canonical name (it likely also carries a fuller
    address the registry's bare name lacks); (3) the canonical name alone as
    last resort (better than a source-channel-handle bug like "suho39")."""
    reg = venues.lookup(place)
    if reg and reg.get("address"):
        return reg["address"]
    canonical = reg.get("canonical") if reg else None
    if canonical and canonical.lower() in (place or "").lower():
        return place
    return canonical or place or ""


def geocode(place: str) -> tuple[str, str] | None:
    """Return (lat, lon) as strings, or None if not found / no API key / every
    candidate falls outside the Kaliningrad region (a wrong-region match, not
    a real answer — see LAT_RANGE/LON_RANGE)."""
    if not place:
        return None
    reg = venues.lookup(place)
    if reg and reg.get("lat") is not None and reg.get("lon") is not None:
        try:
            lat_f, lon_f = float(reg["lat"]), float(reg["lon"])
            if _in_region(lat_f, lon_f):
                return str(reg["lat"]), str(reg["lon"])
        except (TypeError, ValueError):
            pass
    if not YANDEX_GEOCODER_KEY:
        return None
    # a comma between city and street matters: without it, Yandex sometimes
    # ignores the city entirely and matches the street+number alone against a
    # same-named street somewhere else in the CIS (seen with "Парадная
    # набережная, 3" resolving to Tajikistan/Kyrgyzstan/Kazakhstan instead)
    query = f"{CITY}, {query_for(place)}"
    url = "https://geocode-maps.yandex.ru/1.x/?" + urllib.parse.urlencode({
        "apikey": YANDEX_GEOCODER_KEY, "geocode": query, "format": "json",
        "lang": "ru_RU", "results": 3,
    })
    req = urllib.request.Request(url, headers={"User-Agent": "kld-events-bot"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode())
    members = (data.get("response", {}).get("GeoObjectCollection", {})
               .get("featureMember", []))
    for m in members:
        pos = m["GeoObject"]["Point"]["pos"]  # "lon lat", space-separated
        lon, lat = pos.split()
        if _in_region(float(lat), float(lon)):
            return lat, lon
    return None
