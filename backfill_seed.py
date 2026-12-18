"""
Seed: scan sources for already-posted UPCOMING events (date >= CUTOFF), insert
them into the DB as pending, and send you a moderation card for each (buttons
handled by the running service). Auto-publish is disabled for seeds (post_at=None)
so nothing goes out without your ✅. Run on the server.
"""

import asyncio
import json
import shutil
import urllib.request
from datetime import date, timedelta

from telethon import TelegramClient

import db
import render
from config import (API_ID, API_HASH, telethon_proxy, load_sources,
                    BOT_TOKEN, MOD_CHAT, MEDIA_DIR, HORIZON_DAYS,
                    source_chat, source_topic, source_label)
import telegraph
from normalizer import normalize_all_chunked
from composer import compose
from reader import _looks_like_event, _find_duplicate, _find_photo_for, _venue_avatar_path

CUTOFF = (date.today() + timedelta(days=1)).isoformat()  # tomorrow onward (skip today/past)
PER_SOURCE = 15
MAX_LLM = 160
MAX_SEED = 45
MAX_TG_LINKS = 12   # per digest post — cap LLM on 15-19-link aggregator digests


def send_card(rid: int, ev: dict) -> None:
    import os
    card = f"🌱 <b>Засев</b> · {ev['source']}\n\n{render.fmt(ev)}"
    kb = {"inline_keyboard": [
        [{"text": "✅ Опубликовать", "callback_data": f"ok:{rid}"},
         {"text": "✏️ Править", "callback_data": f"ed:{rid}"}],
        [{"text": "🕒 Отложить", "callback_data": f"sc:{rid}"},
         {"text": "🗑 Пропустить", "callback_data": f"no:{rid}"}]]}
    mp = ev.get("media_path")
    try:
        if mp and os.path.exists(mp) and len(card) <= 1024:  # photo card
            bnd = "----kldseed"
            b = b""
            for k, v in {"chat_id": str(int(MOD_CHAT)), "caption": card,
                         "parse_mode": "HTML", "reply_markup": json.dumps(kb)}.items():
                b += f"--{bnd}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n".encode() + v.encode() + b"\r\n"
            b += f"--{bnd}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"e.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n".encode() + open(mp, "rb").read() + b"\r\n"
            b += f"--{bnd}--\r\n".encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
                                         data=b, headers={"Content-Type": f"multipart/form-data; boundary={bnd}"})
        else:  # text card
            body = json.dumps({"chat_id": int(MOD_CHAT), "text": card, "parse_mode": "HTML",
                               "disable_web_page_preview": True, "reply_markup": kb}).encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                                         data=body, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=30)
    except Exception as e:
        print(f"  card send failed #{rid}: {e}")


async def main() -> None:
    db.init()
    shutil.copyfile("kld_reader_session.session", "kld_seed.session")
    client = TelegramClient("kld_seed", API_ID, API_HASH, proxy=telethon_proxy())
    await client.start()

    import scheduling
    state = {"seeded": 0, "n_llm": 0}

    async def seed_all(text, source, source_url, post_date, media_path=None):
        """Normalize EVERY event out of one post/article → filter → dedup →
        schedule → card each. A digest post shares one photo across several
        unrelated events, so only the first split-out event falls back to it;
        the rest try to borrow a picture from a similar past occurrence first.
        Returns 'stop' if a cap was hit, True if at least one was seeded, else
        None."""
        if state["seeded"] >= MAX_SEED or state["n_llm"] >= MAX_LLM:
            return "stop"
        state["n_llm"] += 1
        events = await normalize_all_chunked(text, source=source, post_date=post_date)
        horizon = (date.today() + timedelta(days=HORIZON_DAYS)).isoformat()
        seeded_any = False
        for i, ev in enumerate(events):
            eff_end = ev.get("date_end") or ev.get("date")
            if (not eff_end or eff_end < CUTOFF or ev["date"] > horizon
                    or ev.get("is_grand") or not ev.get("in_city")
                    or ev.get("is_personal_request")):
                continue  # past/far/grand/other-region/personal "looking for company" ad
            if db.exists(ev["dedup_hash"]) or _find_duplicate(ev):
                continue
            ev["source_url"] = source_url
            ev["media_path"] = (_find_photo_for(ev) or (media_path if i == 0 else None)
                                 or await _venue_avatar_path(client, ev.get("place")))
            ev["headline"], ev["body"] = await compose(ev)
            _slot = (scheduling.optimal_slot(ev, urgent=ev.get("limited_slots"))
                     if ev.get("date") and scheduling.has_details(ev) else None)
            ev["post_at"] = _slot.isoformat() if _slot is not None else None
            rid = db.insert_pending(ev)
            if rid > 0:
                send_card(rid, ev)
                state["seeded"] += 1
                seeded_any = True
                print(f"  +{ev['date']} {ev['title'][:40]} ({source})")
                if state["seeded"] >= MAX_SEED:
                    return "stop"
        return True if seeded_any else None

    for s in load_sources():
        if state["seeded"] >= MAX_SEED or state["n_llm"] >= MAX_LLM:
            break
        chat, topic, label = source_chat(s), source_topic(s), source_label(s)
        try:
            async for m in client.iter_messages(chat, limit=PER_SOURCE, reply_to=topic):
                if state["seeded"] >= MAX_SEED or state["n_llm"] >= MAX_LLM:
                    break
                t = m.message or ""
                pd = m.date.date() if m.date else date.today()
                try:
                    ent = await m.get_chat()
                    uname = getattr(ent, "username", None)
                    msg_url = (f"https://t.me/{uname}/{m.id}" if uname
                               else f"https://t.me/c/{str(m.chat_id).replace('-100','',1).lstrip('-')}/{m.id}")
                except Exception:
                    msg_url = None
                # aggregator digest: each telegra.ph link is a separate event whose
                # real details live in the article — pull that instead of the thin post
                tg_urls = telegraph.extract_urls(t, m.entities)
                if tg_urls:
                    for url in tg_urls[:MAX_TG_LINKS]:
                        art = await telegraph.fetch_text(url)
                        if not art:
                            continue
                        if await seed_all(art, label, url, pd) == "stop":
                            break
                    continue
                # plain post — may still list several unrelated events (a text
                # digest, not just one) — seed_all splits them
                if len(t) < 15 or not _looks_like_event(t):
                    continue
                media = None
                if m.photo:
                    try:
                        MEDIA_DIR.mkdir(exist_ok=True)
                        media = await m.download_media(file=str(MEDIA_DIR))
                    except Exception:
                        pass
                await seed_all(t, label, msg_url, pd, media)
        except Exception as e:
            print(f"skip {label}: {type(e).__name__}")
    print(f"\nЗасеяно карточек: {state['seeded']} (LLM-вызовов: {state['n_llm']})")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
