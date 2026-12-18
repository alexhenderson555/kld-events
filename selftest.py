"""
Offline integration test of the non-LLM machinery (no API key, no Telegram).
Exercises DB schema + dedup + render + digest + scheduler helpers together,
catching integration bugs that py_compile can't (column mismatches etc.).

    python selftest.py
"""

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import db

# point the DB at a throwaway file before init
db.DB_PATH = Path(tempfile.gettempdir()) / "kld_selftest.db"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
db.init()

import render  # imported after db so it shares the same DB_PATH module object

ok = 0
def check(cond, label):
    global ok
    assert cond, f"FAILED: {label}"
    ok += 1
    print(f"  ok · {label}")

past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
soon_date = (datetime.now(timezone.utc) + timedelta(days=2)).date().isoformat()

ev = {
    "dedup_hash": "hash_a", "source": "@testbar", "raw_text": "…",
    "title": "Разговорный клуб", "category": "разговорный клуб",
    "date": soon_date, "time": "19:00", "place": "бар Терапия, ул. Больничная 5",
    "url": "https://t.me/x/1", "venue_link": "@terapiabar",
    "price": "300 ₽", "reg_info": "по записи", "reg_contact": "@kld_speaking",
    "summary": "Болтаем по-английски", "headline": "Английский по пятницам",
    "body": "Уровень B1+, приходи.", "media_path": None, "post_at": past,
}

rid = db.insert_pending(ev)
check(rid > 0, "insert_pending returns id")
check(db.exists("hash_a"), "exists() finds it")
check(db.insert_pending(ev) == -1, "exact dedup (same hash) rejected")

got = db.get(rid)
post = render.fmt(got)
check("Английский по пятницам" in post, "render: headline")
check("yandex.ru/maps" in post, "render: address -> Yandex Maps link")
check("300" in post and "💰" in post, "render: price line")
check('href="https://t.me/kld_speaking"' in post, "render: registration contact clickable")
hw = render.human_when("2026-07-09", "19:00")
check("9 июля" in hw and "19:00" in hw and "," in hw, f"human date format ({hw})")
got["source_url"] = "https://t.me/signalkld/42"
check('href="https://t.me/signalkld/42">подробнее' in render.fmt(got),
      "render: подробнее links to original post")
check('#Кёниг_Разговорный' in render.fmt(got), "render: branded category hashtag")

due = db.due_for_posting(datetime.now(timezone.utc).isoformat())
check(any(d["id"] == rid for d in due), "scheduler: event is due (post_at in past)")

db.set_status(rid, "posted")
check("Английский по пятницам" in render.digest_text(), "digest: shows posted event")

# snooze / pending / edit
ev2 = {**ev, "dedup_hash": "hash_b", "headline": "Настолки", "category": "настолки",
       "post_at": (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()}
rid2 = db.insert_pending(ev2)
check(rid2 > 0, "second event inserted")
db.set_post_at(rid2, (datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
check(any(p["id"] == rid2 for p in db.list_pending()), "list_pending shows snoozed event")
db.update_text(rid2, "Новый заголовок", "Новое описание")
check(db.get(rid2)["headline"] == "Новый заголовок", "update_text works")

# cross-source fuzzy dedup at the DB layer
same_day = db.events_on_date(soon_date)
check(any("терапия" in (e.get("place") or "").lower() for e in same_day),
      "events_on_date returns same-day events (fuzzy dedup source)")

# ---- community layer (движи / RSVP) ----
import community

evc = db.get(rid)  # a published event
did = community.ensure_dvizh_for_event(evc)
check(did > 0, "ensure_dvizh_for_event creates a dvizh")
check(community.ensure_dvizh_for_event(evc) == did, "same event -> same dvizh (no dup)")

check(db.add_going(did, 111) is True, "add_going: new RSVP")
check(db.add_going(did, 111) is False, "add_going: duplicate press ignored")
db.add_going(did, 222)
check(db.going_count(did) == 2, "going_count")
check(set(db.going_users(did)) == {111, 222}, "going_users")

b0 = community.going_button(did, 0)
b2 = community.going_button(did, 2)
check(b0.text == "🔥 Пойду" and b2.text == "🔥 Пойду (2)", "going_button counter label")

community.CHAT = "@niche_kld"
blink = community.going_button(did, 2, topic_id=5)
check(hasattr(blink, "url"), "going_button becomes a URL button once topic exists")
check(community._topic_link(5) == "https://t.me/niche_kld/5", "topic link (public @chat)")
community.CHAT = "-1001234567890"
check(community._topic_link(5) == "https://t.me/c/1234567890/5", "topic link (private -100 id)")

from telethon.tl.types import MessageActionTopicCreate
class _Msg:  id = 777; action = MessageActionTopicCreate(title="x", icon_color=0)
class _Upd:  message = _Msg()
class _Res:  updates = [_Upd()]
check(community._extract_topic_id(_Res()) == 777, "extract topic_id from CreateForumTopic result")

# photo-report: dvizh lookup by topic id
db.update_dvizh(did, topic_id=4242, channel_msg_id=999)
found_d = db.dvizh_by_topic(4242)
check(found_d and found_d["channel_msg_id"] == 999, "dvizh_by_topic finds the announcement to comment under")

# comment-based RSVP (regular posts can't carry a button — see community.py)
check(db.dvizh_by_channel_msg(999) and db.dvizh_by_channel_msg(999)["id"] == did,
      "dvizh_by_channel_msg resolves a comment's thread root back to its dvizh")
check(db.dvizh_by_channel_msg(123456) is None,
      "dvizh_by_channel_msg: unknown channel post -> None")

check(community._is_affirmative("+"), "_is_affirmative: bare +")
check(community._is_affirmative(" Иду! "), "_is_affirmative: case/whitespace/punctuation tolerant")
check(not community._is_affirmative("+1 к предыдущему"), "_is_affirmative: not a substring match")
check(not community._is_affirmative("я бы хотел, но не смогу"), "_is_affirmative: no false positive on a longer reply")

# a second event, same category as `evc` — used to verify cross-promotion
# targets the right people: interested via a past "+" elsewhere (111, 222 —
# both already RSVP'd on `did` above), minus whoever's already covered by a
# normal /subs notification (222) or already going to THIS gathering (333,
# added directly below).
ev3 = dict(ev); ev3["dedup_hash"] = "hash_c"
rid3 = db.insert_pending(ev3)
did3 = community.ensure_dvizh_for_event(db.get(rid3))
db.add_going(did3, 333)   # user 333 is already going to THIS gathering
db.toggle_subscription(222, evc["category"])  # user 222 already gets this category's normal notify

targets = set(db.users_interested_in_category(evc["category"], did3))
check(targets == {111, 222}, f"users_interested_in_category: past RSVPs in category, excluding this dvizh's own ({targets})")
cross_promote_targets = targets - set(db.get_users_for_category(evc["category"])) - set(db.going_users(did3))
check(cross_promote_targets == {111}, f"cross-promote targets exclude already-subscribed and already-going ({cross_promote_targets})")

# report helpers (album support)
cap = community._report_caption(db.get_dvizh(did))
check("📸 Как прошло" in cap and "~2" in cap, "report caption with attendee count")
check(community._is_report("класс! #отчет") and not community._is_report("просто фото"),
      "report trigger detection")
class _RT:  reply_to_top_id = 4242; reply_to_msg_id = 1
class _M:   reply_to = _RT()
check(community._topic_of(_M()) == 4242, "topic_of reads the thread root id")

# deferred publishing: time parsers + scheduled queue
import moderator
check(moderator._sched_time("+60") is not None, "sched preset +60")
check(moderator._sched_time("m18") is not None, "sched preset завтра 18")
check(moderator._sched_time("junk") is None, "sched preset rejects junk")
check(moderator._parse_when("18:00") is not None, "parse_when HH:MM")
check(moderator._parse_when("12.07 18:00") is not None, "parse_when DD.MM HH:MM")
check(moderator._parse_when("завтра 15:00") is not None, "parse_when завтра HH:MM")
check(moderator._parse_when("ерунда") is None, "parse_when rejects junk")

sev = {**ev, "dedup_hash": "hash_sched"}
sid = db.insert_pending(sev)
db.set_status(sid, "scheduled")
db.set_post_at(sid, (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())
now_iso2 = datetime.now(timezone.utc).isoformat()
check(any(x["id"] == sid for x in db.due_scheduled(now_iso2)), "due_scheduled returns due scheduled event")
check(all(x["id"] != sid for x in db.due_for_posting(now_iso2)), "scheduled not double-counted as pending")

# fuzzy cross-source dedup + dead-letter + is_grand + idempotent migrations
import reader
db.insert_pending({**ev, "dedup_hash": "h_sig", "place": "Сигнал",
                   "date": soon_date, "time": "19:00", "title": "Философский клуб"})
check(reader._find_duplicate({"date": soon_date, "time": "19:00",
      "place": "Арт-пространство «Сигнал», ул. Леонова 22", "title": "Клуб философии"}) is not None,
      "fuzzy dedup: reworded venue caught")
check(reader._find_duplicate({"date": soon_date, "time": "12:00",
      "place": "Бар Дредноут", "title": "Квиз вечер"}) is None,
      "fuzzy dedup: different venue+time not merged")

db.deadletter_add("сырой пост", "@src", "https://t.me/src/1", soon_date)
check(db.deadletter_count() >= 1, "deadletter add/count")

gid = db.insert_pending({**ev, "dedup_hash": "h_grand", "is_grand": True})
check(db.get(gid)["is_grand"] == 1, "is_grand persisted")
db.init()  # migrations must be idempotent (no error on existing DB)
check(True, "db.init idempotent")

# taste learning + merge/enrich
import taste as _taste
db.record_decision({"id": 1, "source": "@a", "category": "настолки", "is_grand": 0}, 1)
db.record_decision({"id": 2, "source": "@a", "category": "настолки", "is_grand": 0}, 1)
db.record_decision({"id": 3, "source": "@b", "category": "вечеринка/бар", "is_grand": 1}, 0)
st = db.decision_stats()
check(st["overall"] == [1, 2], "decision_stats: 1 reject / 2 approve")
sc_good = _taste.taste_score("@a", "настолки", False)
sc_grand = _taste.taste_score("@b", "вечеринка/бар", True)
check(0 <= sc_good <= 1 and 0 <= sc_grand <= 1, "taste_score in [0,1]")
check(sc_good > sc_grand, "approved niche scores higher than rejected grand")

uid = db.insert_pending({**ev, "dedup_hash": "h_merge", "time": None, "price": None})
db.update_event(uid, time="20:00", price="бесплатно")
row = db.get(uid)
check(row["time"] == "20:00" and row["price"] == "бесплатно", "update_event patches empty fields")

db.DB_PATH.unlink(missing_ok=True)
print(f"\nALL {ok} CHECKS PASSED")
