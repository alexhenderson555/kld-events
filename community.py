"""
Community layer — turns the feed into a place people gather.

  · "🔥 Пойду (N)" button — only on /dvizh posts (see below). A regular event
    post can't carry it: Telegram drops the native "💬 N комментариев" button
    the instant a post has any inline keyboard, and comments are that post's
    actual engagement surface. So a regular post's RSVP signal instead comes
    from the comment thread itself — a literal "+"/"иду"/etc. reply (see
    on_comment_rsvp) — with the same downstream effect: at GATHER_THRESHOLD a
    coordination thread auto-opens in TG_CHAT and everyone counted is pinged,
    plus people who've shown interest in the same category before (via past
    "+"s) get a one-time heads-up DM.
  · /dvizh <текст> in the chat — a user proposes a gathering; it's normalized +
    written up, goes through your moderation, then published to the channel
    WITH the button (it's not one of the regular auto-posted event cards, so
    the comments-button tradeoff doesn't apply), plus its own coordination
    thread (Telegram forum topic).

Uses Telegram forum Topics: the community chat (TG_CHAT) must be a supergroup
with Topics enabled and the bot an admin with "manage topics". The comment-
based RSVP path needs TG_DISCUSSION (the channel's linked discussion group)
set. Either being unset just means that path's RSVP counting is inactive —
nothing else breaks.

LLM imports are lazy (inside handlers) so this module loads without an API key.
"""

import html
import random

from telethon import Button, events
from telethon.errors import MessageNotModifiedError
from telethon.tl.functions.messages import CreateForumTopicRequest
from telethon.tl.types import MessageActionTopicCreate

import db
import render
from config import (PUBLISH_CHANNEL, MOD_CHAT, CHAT, GATHER_THRESHOLD,
                    DISCUSSION_CHAT, CHANNEL_URL, TZ_OFFSET_HOURS)

# Regular event posts can't carry an inline "Пойду" button — Telegram
# suppresses the native "💬 N комментариев" button the moment a post has any
# inline keyboard, and comments are the actual engagement surface for those
# posts (real constraint, hit and reverted before this). So RSVP for a normal
# post is read out of the comment thread itself instead: a narrow, literal
# affirmative reply counts as "+", no button involved.
_AFFIRM = {"+", "+1", "иду", "я иду", "в деле", "я в деле"}


def _is_affirmative(text: str) -> bool:
    return (text or "").strip().lower().rstrip("!.,") in _AFFIRM


def _dvizh_ev(d: dict) -> dict:
    """Adapt a dvizh row to the shape render.fmt expects."""
    return {
        "category": None, "headline": d.get("headline"), "title": d.get("title"),
        "body": d.get("body"), "date": d.get("date"), "time": d.get("time"),
        "place": d.get("place"),
    }


def _source_ev(d: dict) -> dict:
    """The event/dvizh dict to re-render a channel post from (for edits)."""
    if d.get("event_id"):
        ev = db.get(d["event_id"])
        if ev:
            return ev
    return _dvizh_ev(d)


def _topic_link(topic_id: int) -> str | None:
    if not CHAT or not topic_id:
        return None
    if str(CHAT).startswith("@"):
        return f"https://t.me/{str(CHAT)[1:]}/{topic_id}"
    internal = str(CHAT).replace("-100", "", 1).lstrip("-")
    return f"https://t.me/c/{internal}/{topic_id}"


def going_button(dvizh_id: int, count: int, topic_id: int | None = None):
    """Counter button, or a link to the thread once it's open."""
    link = _topic_link(topic_id) if topic_id else None
    if link:
        return Button.url("🔥 Ветка сбора →", link)
    label = "🔥 Пойду" if count <= 0 else f"🔥 Пойду ({count})"
    return Button.inline(label, f"go:{dvizh_id}".encode())


def ensure_dvizh_for_event(ev: dict) -> int:
    """Get (or lazily create) the dvizh row backing a published event's RSVP.
    channel_msg_id is what lets a comment on the post be resolved back to this
    row later (see on_comment_rsvp below) — pass it whenever known."""
    existing = db.dvizh_for_event(ev["id"])
    if existing:
        return existing["id"]
    did = db.create_dvizh({
        "event_id": ev["id"], "organizer_id": None,
        "title": ev.get("title"), "date": ev.get("date"), "time": ev.get("time"),
        "place": ev.get("place"), "headline": ev.get("headline"),
        "body": ev.get("body"), "status": "published",
    })
    if ev.get("post_msg_id"):
        db.update_dvizh(did, channel_msg_id=ev["post_msg_id"])
    return did


def _extract_topic_id(result) -> int | None:
    for u in getattr(result, "updates", []) or []:
        msg = getattr(u, "message", None)
        if msg and isinstance(getattr(msg, "action", None), MessageActionTopicCreate):
            return msg.id
    return None


def _topic_of(msg) -> int | None:
    """The forum topic id a message sits in (root of its thread)."""
    rt = getattr(msg, "reply_to", None)
    if not rt:
        return None
    return getattr(rt, "reply_to_top_id", None) or getattr(rt, "reply_to_msg_id", None)


def _is_report(text: str) -> bool:
    t = (text or "").lower()
    return any(k in t for k in ("/otchet", "#отчет", "#отчёт"))


def _report_caption(d: dict) -> str:
    n = db.going_count(d["id"])
    cap = f"📸 Как прошло: {d.get('headline') or d.get('title') or 'движ'}"
    if n:
        cap += f"\nбыли ~{n}"
    return cap


def attach(bot) -> None:
    """Register community handlers on the bot and expose helpers it needs."""

    async def create_topic(d: dict) -> int | None:
        if not CHAT:
            return None
        title = (f"{d.get('date') or ''} {d.get('headline') or d.get('title') or 'Движ'}"
                 ).strip()[:100]
        try:
            peer = await bot.get_input_entity(CHAT)
            res = await bot(CreateForumTopicRequest(
                peer=peer, title=title, random_id=random.randrange(1, 2**31)))
            topic_id = _extract_topic_id(res)
            if topic_id:
                # seed the thread with the event context
                await bot.send_message(CHAT, render.fmt(_source_ev(d)),
                                       reply_to=topic_id, link_preview=False)
            return topic_id
        except Exception as e:
            print(f"[community] create_topic failed: {e}")
            return None

    async def open_gathering(dvizh_id: int) -> None:
        d = db.get_dvizh(dvizh_id)
        if not d or d.get("topic_id"):
            return
        topic_id = await create_topic(d)
        if not topic_id:
            return
        db.update_dvizh(dvizh_id, topic_id=topic_id)
        # Swap the channel button to a link into the thread — but ONLY for a
        # user-proposed /dvizh post, which was published WITH a button from
        # the start. A regular event post (d["event_id"] set) never had one —
        # adding one now would suppress its native "Comments" button just as
        # surely as if we'd done it at publish time (the whole reason its
        # RSVP came from comment-text in the first place). Its "thread is
        # open" announcement goes out via the comment reply in on_comment_rsvp
        # instead, right after this function returns.
        if d.get("channel_msg_id") and not d.get("event_id"):
            try:
                await bot.edit_message(
                    PUBLISH_CHANNEL, d["channel_msg_id"], render.fmt(_source_ev(d)),
                    buttons=[[going_button(dvizh_id, 0, topic_id)]], link_preview=False)
            except MessageNotModifiedError:
                pass
            except Exception as e:
                print(f"[community] button swap failed: {e}")
        # ping everyone who's in
        uids = db.going_users(dvizh_id)
        pings = " ".join(f'<a href="tg://user?id={u}">·</a>' for u in uids)
        await bot.send_message(
            CHAT, f"Набралось, собираемся тут! Кто откуда, что берём — пишем сюда. {pings}",
            reply_to=topic_id, link_preview=False)

    bot._community_open_gathering = open_gathering  # exposed for tests/reuse

    async def cross_promote(d: dict, ev: dict) -> None:
        """DM people who've RSVP'd '+' to a past gathering in this same
        category but aren't already on its /subs list (those already got the
        normal publish-time notification — this would just double it) and
        aren't already going to THIS one. Fires once, at the moment a
        gathering first crosses GATHER_THRESHOLD, not on every '+' after."""
        category = ev.get("category")
        if not category:
            return
        interested = set(db.users_interested_in_category(category, d["id"]))
        targets = (interested - set(db.get_users_for_category(category))
                   - set(db.going_users(d["id"])))
        if not targets:
            return
        headline = html.escape(d.get("headline") or d.get("title") or "движ")
        link = (f"{CHANNEL_URL}/{d['channel_msg_id']}"
                if CHANNEL_URL and d.get("channel_msg_id") else CHANNEL_URL)
        text = f"На «{headline}» уже набирается компания — вдруг тоже интересно: {html.escape(link or '')}"
        for uid in targets:
            try:
                await bot.send_message(uid, text, link_preview=False)
            except Exception as e:
                print(f"[community] cross-promote DM to {uid} failed: {e}")

    # ---- "+" in comments -> RSVP for a regular (button-less) event post ----
    # Regular posts never get the "Пойду" button (see module docstring), so
    # their RSVP signal has to come from the comment thread itself: a reply
    # that IS, verbatim, one of a short affirmative list. Deliberately narrow
    # — undercounting (someone phrases it differently) is fine, a false
    # positive on an unrelated comment is not.
    if DISCUSSION_CHAT:
        @bot.on(events.NewMessage(chats=DISCUSSION_CHAT,
                                  func=lambda e: _is_affirmative(e.raw_text)))
        async def on_comment_rsvp(event):
            root_id = _topic_of(event.message)
            if not root_id:
                return  # a bare "+" not inside any thread — nothing to attach it to
            try:
                root_msg = await bot.get_messages(DISCUSSION_CHAT, ids=root_id)
            except Exception:
                return
            fwd = getattr(root_msg, "fwd_from", None) if root_msg else None
            channel_post_id = getattr(fwd, "channel_post", None) if fwd else None
            if not channel_post_id:
                return  # thread root isn't an auto-forwarded channel post
            d = db.dvizh_by_channel_msg(channel_post_id)
            if not d:
                return  # event published before this feature, or dvizh setup failed
            if not db.add_going(d["id"], event.sender_id):
                return  # already counted this user
            cnt = db.going_count(d["id"])
            if d.get("topic_id") or cnt < GATHER_THRESHOLD:
                return  # counted silently — no reason to post something every time
            await open_gathering(d["id"])
            d2 = db.get_dvizh(d["id"]) or d
            link = _topic_link(d2.get("topic_id"))
            if link:
                try:
                    await event.reply(f"🔥 Собралось {cnt} — открыл ветку сбора: {link}")
                except Exception as e:
                    print(f"[community] threshold reply failed: {e}")
            ev = db.get(d["event_id"]) if d.get("event_id") else None
            if ev:
                await cross_promote(d2, ev)

    # ---- "Пойду" on event posts -------------------------------------------
    @bot.on(events.CallbackQuery(pattern=rb"go:(\d+)"))
    async def on_going(event):
        dvizh_id = int(event.data_match.group(1))
        d = db.get_dvizh(dvizh_id)
        if not d:
            await event.answer("Движ не найден", alert=True)
            return
        is_new = db.add_going(dvizh_id, event.sender_id)
        if not is_new:
            await event.answer("Ты уже в деле 👍")
            return
        cnt = db.going_count(dvizh_id)
        if not d.get("topic_id") and cnt >= GATHER_THRESHOLD:
            await open_gathering(dvizh_id)
        else:
            try:
                await event.edit(render.fmt(_source_ev(d)),
                                 buttons=[[going_button(dvizh_id, cnt, d.get("topic_id"))]],
                                 link_preview=False)
            except MessageNotModifiedError:
                pass
        await event.answer("Ты в деле! 🔥")

    # ---- /dvizh — user proposes a gathering -------------------------------
    @bot.on(events.NewMessage(pattern=r"/dvizh"))
    async def on_dvizh(event):
        text = event.raw_text.partition(" ")[2].strip()
        if not text:
            await event.reply(
                "Предложи движ одним сообщением: что, когда, где.\n"
                "Напр.: <code>/dvizh шашлыки на Балтийской косе в субботу в 15:00, "
                "сбор у парома</code>")
            return
        from datetime import datetime, timedelta, timezone
        from llm import LLMUnavailable
        from normalizer import normalize
        from composer import compose
        local_today = (datetime.now(timezone.utc) + timedelta(hours=TZ_OFFSET_HOURS)).date()
        try:
            ev = await normalize(text, source="движ из чата", post_date=local_today)
        except LLMUnavailable:
            await event.reply("Сервис разбора временно недоступен — попробуй ещё раз чуть позже.")
            return
        if not ev:
            await event.reply("Не понял движ — укажи хотя бы что собираем и когда.")
            return
        ev["headline"], ev["body"] = await compose(ev)
        did = db.create_dvizh({
            "event_id": None, "organizer_id": event.sender_id,
            "title": ev.get("title"), "date": ev.get("date"), "time": ev.get("time"),
            "place": ev.get("place"), "headline": ev.get("headline"),
            "body": ev.get("body"), "status": "pending",
        })
        card = f"🆕 Движ от пользователя (#{did})\n\n{render.fmt(_dvizh_ev(db.get_dvizh(did)))}"
        await bot.send_message(
            MOD_CHAT, card, link_preview=False,
            buttons=[[Button.inline("✅ Опубликовать", f"dok:{did}".encode()),
                      Button.inline("🗑 Отклонить", f"dno:{did}".encode())]])
        await event.reply("Отправил на модерацию — как одобрят, появится в канале с веткой сбора.")

    # ---- photo report -> separate channel post quoting the announcement ----
    async def _post_report(event, media, topic_id):
        """Repost photo(s) as a channel post replying to the event's announcement."""
        d = db.dvizh_by_topic(topic_id) if topic_id else None
        if not d or not d.get("channel_msg_id"):
            await event.reply("Кидай фото-отчёт внутри ветки сбора движа (там, где обсуждали).")
            return
        try:
            await bot.send_file(PUBLISH_CHANNEL, media,
                                reply_to=d["channel_msg_id"], caption=_report_caption(d))
            await event.reply("Выложил отчёт постом со ссылкой на анонс ✅")
        except Exception as e:
            await event.reply(f"Не смог выложить отчёт: {e}")

    if CHAT:
        # single photo
        @bot.on(events.NewMessage(chats=CHAT, func=lambda e: bool(e.photo)))
        async def on_report(event):
            if event.message.grouped_id:
                return  # part of an album — handled by the Album handler below
            if not _is_report(event.raw_text):
                return
            await _post_report(event, event.message, _topic_of(event.message))

        # album (media group) -> one post with all photos
        @bot.on(events.Album(chats=CHAT))
        async def on_report_album(event):
            if not _is_report(event.text):
                return
            media = [m.media for m in event.messages if m.media]
            await _post_report(event, media, _topic_of(event.messages[0]))

    @bot.on(events.CallbackQuery(pattern=rb"(dok|dno):(\d+)"))
    async def on_dvizh_decision(event):
        if str(event.chat_id) != str(MOD_CHAT) and str(event.sender_id) != str(MOD_CHAT):
            await event.answer("Нет доступа", alert=True)
            return
        action = event.data_match.group(1).decode()
        did = int(event.data_match.group(2))
        d = db.get_dvizh(did)
        if not d:
            await event.answer("Движ не найден", alert=True)
            return
        title_safe = html.escape(d.get("headline") or d.get("title") or "движ")
        if action == "dno":
            db.update_dvizh(did, status="rejected")
            await event.edit(f"🗑 Отклонён движ: {title_safe}")
            return
        # publish the движ to the channel + open its thread immediately
        try:
            msg = await bot.send_message(
                PUBLISH_CHANNEL, render.fmt(_dvizh_ev(d)),
                buttons=[[going_button(did, 0)]], link_preview=False)
            db.update_dvizh(did, channel_msg_id=msg.id, status="published")
            if d.get("organizer_id"):
                db.add_going(did, d["organizer_id"])  # organizer is in by default
            await open_gathering(did)
            await event.edit(f"✅ Опубликован движ: {title_safe}")
        except Exception as e:
            await event.edit(f"⚠️ Не удалось опубликовать движ: {html.escape(str(e))}")
