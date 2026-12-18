import asyncio
import os
from aiohttp import web
import db
import render
import scheduling
import local_geo
import editorial

_STATIC_DIR = os.path.join(os.path.dirname(__file__), "webapp")


async def handle_events(request):
    try:
        await asyncio.to_thread(local_geo.index)
        events = render.board_safe(db.upcoming(limit=600,days=30))
        db.load_board_post_ids(events)
        result = []
        for ev in events:
            if ev["status"] not in ("pending", "scheduled", "posted"):
                continue
            if not ev.get("date") or scheduling.has_ended(ev):
                continue
            point = local_geo.event_point(ev)
            lat,lon,address = point or (None,None,None)
            place = ev.get("place")
            if place == "замок Тапиау Янтарный комбинат, г. Гвардейск":
                place = "Замок Тапиау, Гвардейск"
            result.append({
                "address": address,
                "warning": local_geo.warning(ev),
                "signup": render.needs_signup(ev),
                "id": ev["id"],
                "title": editorial.title(ev),
                "date": ev.get("date"),
                "date_end": ev.get("date_end"),
                "time": ev.get("time"),
                "place": place,
                "price": ev.get("price"),
                "free": bool(render.confirmed_free(ev)),
                "lat": lat,
                "lon": lon,
                "category": ev.get("category"),
                "summary": ev.get("body") or ev.get("summary"),
                "status": ev["status"],
                "is_premium": bool(ev.get("is_premium")),
                "link": render._digest_link(ev),
            })
        return web.json_response(result, headers={"Access-Control-Allow-Origin": "*"})
    except Exception as e:
        print(f"[api] Error: {e}")
        return web.json_response(
            {"error": "События временно недоступны"},
            status=500,
            headers={"Access-Control-Allow-Origin": "*"},
        )


async def handle_options(request):
    return web.Response(headers={
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
    })


async def handle_map_index(request):
    index_path = os.path.join(_STATIC_DIR, "index.html")
    if os.path.exists(index_path):
        # Telegram's in-app Mini App WebView caches aggressively and has no
        # UI to force a hard refresh — without an explicit no-cache directive
        # a user can be stuck on a stale build indefinitely after any change.
        return web.FileResponse(index_path, headers={
            "Cache-Control": "no-cache, must-revalidate",
        })
    return web.Response(text="Map not found", status=404)


def init_app():
    app = web.Application()
    # Serve events JSON at /events and /map/events
    app.router.add_get('/events', handle_events)
    app.router.add_options('/events', handle_options)
    app.router.add_get('/map/events', handle_events)
    app.router.add_options('/map/events', handle_options)
    
    # Keep legacy /events.json just in case
    app.router.add_get('/events.json', handle_events)
    app.router.add_options('/events.json', handle_options)
    
    if os.path.isdir(_STATIC_DIR):
        app.router.add_get('/', handle_map_index)
        # aiohttp's static resource 403s on the bare prefix (no trailing
        # slash) instead of redirecting — send people who typed/linked it
        # without the slash to the version that actually works.
        app.router.add_get('/map', lambda r: web.HTTPFound('/map/'))
        app.router.add_get('/map/', handle_map_index)
        app.router.add_static('/map/', _STATIC_DIR, show_index=False)
    return app
