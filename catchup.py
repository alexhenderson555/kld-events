import asyncio
import os
from datetime import datetime, timezone, timedelta
from telethon import TelegramClient
import telethon
import db
import config
import telegraph
from normalizer import normalize_all_chunked


async def run_catchup():
    """Scan the recent history of every source and add what the live reader would
    have added. Uses the same intake gates, duplicate check and merge as
    reader.py (grand/other-city/past/cancelled are skipped, a duplicate enriches
    the existing card instead of becoming a second row)."""
    from reader import (apply_admission, feed_media, _text_with_entity_links, _looks_like_event, _find_duplicate, _merge_into, intake_skip_reason,
                        official_chat_announcement,
                        MAX_TG_LINKS)
    print("[catchup] Starting catchup script...")
    db.init()
    _bio_cache = {}

    # Look back CATCHUP_DAYS (default 3): announcements can sit a week before the event.
    cutoff = datetime.now(timezone.utc) - timedelta(days=int(os.environ.get("CATCHUP_DAYS", "3")))
    print(f"[catchup] Fetching messages since {cutoff.isoformat()}")

    # Setup the Telethon client identically to reader.py
    client_args = {
        # CATCHUP_SESSION lets this run on a COPY of the reader session so it does
        # not fight the running service for the SQLite session file.
        "session": os.environ.get("CATCHUP_SESSION", "kld_reader_session"),
        "api_id": config.API_ID,
        "api_hash": config.API_HASH,
        "system_version": "4.16.30-vxCUSTOM"
    }
    proxy = config.telethon_proxy()
    if proxy:
        client_args["proxy"] = proxy

    client = TelegramClient(**client_args)
    await client.start()

    sources = config.load_sources()
    shard = os.environ.get("CATCHUP_SHARD", "")  # "i/n": take every n-th source, for parallel runs
    if shard:
        i, n = (int(x) for x in shard.split("/"))
        sources = sources[i::n]
    only = os.environ.get("CATCHUP_ONLY", "").strip().lower()  # e.g. "kenigevents": scan just that source
    if only:
        sources = [x for x in sources if only in str(x).lower()]
    print(f"[catchup] Found {len(sources)} sources to check.")

    processed = 0
    merged = 0
    skipped_existing = 0
    skipped_no_event = 0
    skipped_gate = 0
    errors = 0

    for s in sources:
        # Resolve target just like reader does
        uname = None
        target = s
        if isinstance(s, str) and s.startswith("@"):
            uname = s.lstrip("@")
            target = uname
        elif isinstance(s, str) and s.startswith("https://t.me/joinchat/"):
            continue  # invite links are harder, just skip for catchup

        try:
            chat = await client.get_entity(target)
            if not uname and hasattr(chat, "username") and chat.username:
                uname = chat.username
            label = uname or getattr(chat, "title", None)
            if label:
                db.set_telegram_source_kind(label, broadcast=bool(getattr(chat, "broadcast", False)))

            # fetch bio
            try:
                full = await client(telethon.functions.channels.GetFullChannelRequest(chat))
                _bio_cache[s] = full.full_chat.about or ""
            except Exception:
                pass

            bio = _bio_cache.get(s, "")
            if config.is_blocked_source(uname) or config.is_blocked_source(getattr(chat, "title", "")):
                print(f"[catchup] blocked source, skipped: {getattr(chat, 'title', s)}")
                continue

            # iterate recent messages
            async for msg in client.iter_messages(chat, limit=20):
                if not msg.text or len(msg.text) < 15 or not _looks_like_event(msg.text):
                    continue
                if msg.date < cutoff:
                    break  # we reached older messages

                # build source_url
                if uname:
                    source_url = f"https://t.me/{uname}/{msg.id}"
                else:
                    internal = str(msg.chat_id).replace("-100", "", 1).lstrip("-")
                    source_url = f"https://t.me/c/{internal}/{msg.id}"

                # digest posts carry only a title + a link per event; the real details live
                # in the linked telegra.ph article (same handling as reader.py)
                tg_urls = telegraph.extract_urls(msg.text, msg.entities)
                # CATCHUP_REDIGEST=1 re-reads digest posts that an older run stored from the
                # thin digest text only
                redigest = os.environ.get("CATCHUP_REDIGEST") == "1" and bool(tg_urls)

                # Already handled? A rejected row does not count: it may have been
                # rejected by an older, looser version of the intake gates.
                with db.closing(db._conn()) as c:
                    exists = c.execute(
                        "SELECT 1 FROM events WHERE source_url=? AND status != 'rejected'",
                        (source_url,)).fetchone()
                    if exists and not redigest:
                        skipped_existing += 1
                        continue

                print(f"[catchup] Processing: {source_url}")

                source_name = uname if uname else (getattr(chat, "title", str(s)))
                post_date = msg.date.astimezone(timezone(timedelta(hours=config.TZ_OFFSET_HOURS))).date()
                blobs = []  # (text for the LLM, source url of this blob)
                if tg_urls:
                    for u in tg_urls[:MAX_TG_LINKS]:
                        art = await telegraph.fetch_text(u)
                        if art:
                            blobs.append((art, u))
                    if not blobs:
                        print("  -> every article fetch failed")
                        continue
                else:
                    blobs = [(_text_with_entity_links(msg.raw_text, msg.entities), source_url)]
                events = []  # (event, source url for this event)
                try:
                    for blob_text, blob_url in blobs:
                        for attempt in range(4):
                            try:
                                found = await normalize_all_chunked(blob_text, source_name, post_date, source_bio=bio)
                                break
                            except Exception as err:
                                # the gateways rate-limit under load: wait and retry instead of
                                # silently dropping the post
                                if attempt == 3:
                                    raise
                                print(f"  -> LLM busy ({str(err)[:60]}), retry {attempt + 1}/3 in 25s")
                                await asyncio.sleep(25)
                        for e in found:
                            events.append((e, blob_url))
                except Exception as e:
                    print(f"  -> Normalizer error: {e}")
                    errors += 1
                    continue

                if not events:
                    skipped_no_event += 1
                    print("  -> Not an event.")
                    continue

                if redigest:
                    # replace the rows made from the thin digest text by the detailed ones
                    with db.closing(db._conn()) as c:
                        c.execute("UPDATE events SET status='rejected' WHERE source_url=? "
                                  "AND status IN ('pending','scheduled')", (source_url,))
                        c.commit()

                apply_admission(msg, events, source_url)
                post_photo = None
                if msg.photo and len(events) == 1 and events[0][1] == source_url:
                    try:
                        config.MEDIA_DIR.mkdir(exist_ok=True)
                        post_photo = await msg.download_media(file=str(config.MEDIA_DIR))
                    except Exception as e:
                        print(f"  -> photo download failed: {e}")
                official = await official_chat_announcement(client, chat, msg) if events else False
                for idx, (ev, blob_url) in enumerate(events):
                    ev["official_chat_announcement"] = official
                    ev["source_url"] = blob_url
                    ev["media_path"] = feed_media(post_photo)
                    if not ev["media_path"] and "telegra.ph/" in blob_url:
                        ev["media_path"] = await telegraph.download_image(blob_url, config.MEDIA_DIR)

                    reason = intake_skip_reason(ev)
                    if reason == "отмена":
                        gone = _find_duplicate(ev)
                        if gone and gone.get("status") != "posted":
                            db.set_status(gone["id"], "rejected")
                            print(f"  -> Cancellation: withdrew #{gone['id']} {gone.get('title')!r}")
                        skipped_gate += 1
                        continue
                    if reason:
                        skipped_gate += 1
                        print(f"  -> Skipped ({reason}): {ev.get('title')!r}")
                        continue

                    dupe = _find_duplicate(ev)
                    if dupe:
                        _merge_into(dupe, ev)
                        merged += 1
                        print(f"  -> Duplicate of #{dupe['id']}, merged: {ev.get('title')!r}")
                        continue

                    if db.insert_pending(ev) > 0:
                        processed += 1
                        print(f"  -> Extracted: {ev.get('title')}")

                # Be nice to APIs
                await asyncio.sleep(2.5)

        except Exception as e:
            print(f"[catchup] Could not process source {s}: {e}")

    await client.disconnect()

    print("\n--- Catchup Complete ---")
    print(f"Inserted: {processed}")
    print(f"Merged into existing: {merged}")
    print(f"Skipped (already in DB): {skipped_existing}")
    print(f"Skipped (not an event): {skipped_no_event}")
    print(f"Skipped (intake gates): {skipped_gate}")
    print(f"Errors: {errors}")


if __name__ == "__main__":
    asyncio.run(run_catchup())
