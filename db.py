"""
SQLite storage for normalized events.

Deliberately tiny and synchronous — volume is low (tens of events/day), so
plain sqlite3 calls from the async loop are fine. One row per event, with a
dedup hash so the same announcement reposted in three chats lands once.
"""

import sqlite3
from contextlib import closing

from config import DB_PATH, TZ_OFFSET_HOURS

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_hash  TEXT UNIQUE,
    source      TEXT,
    raw_text    TEXT,
    title       TEXT,          -- factual title from extraction
    category    TEXT,
    date        TEXT,          -- ISO yyyy-mm-dd start date, or NULL if unknown
    date_end    TEXT,          -- ISO end date for multi-day runs (exhibitions), else NULL
    time        TEXT,          -- HH:MM, or NULL
    place       TEXT,
    url         TEXT,
    venue_link  TEXT,          -- venue's own TG/IG link, if the post had one
    source_url  TEXT,          -- link to the original announcement post
    price       TEXT,          -- "бесплатно" / "500 ₽" / "донат" / NULL
    reg_info    TEXT,          -- how to get in: free / by booking / prepay
    reg_contact TEXT,          -- @user / phone / link to register through
    summary     TEXT,          -- factual one-liner from extraction
    headline    TEXT,          -- human-written punchy headline for the post
    body        TEXT,          -- human-written short description for the post
    media_path  TEXT,          -- local path to the source photo, or NULL
    post_at     TEXT,          -- ISO datetime: auto-publish deadline
    is_grand    INTEGER DEFAULT 0,   -- looks like a big/ticketed "grand" event
    carded      INTEGER DEFAULT 0,   -- moderation card already sent
    post_msg_id INTEGER,             -- id of the published post in the channel
    status      TEXT DEFAULT 'pending',   -- pending | scheduled | rejected | posted
    created_at  TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- a "движ": either linked to a published event (RSVP/gather) or user-initiated (/dvizh)
CREATE TABLE IF NOT EXISTS dvizhi (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id       INTEGER,      -- linked event row, or NULL for a user-initiated движ
    organizer_id   INTEGER,      -- who started it (NULL for auto from a channel event)
    title          TEXT,
    date           TEXT,
    time           TEXT,
    place          TEXT,
    headline       TEXT,
    body           TEXT,
    topic_id       INTEGER,      -- forum topic id in the chat (NULL until created)
    channel_msg_id INTEGER,      -- announcement message id in the channel
    status         TEXT DEFAULT 'pending',  -- pending | published | rejected
    created_at     TEXT DEFAULT (datetime('now'))
);

-- who pressed "пойду"/"собраться" on a движ
CREATE TABLE IF NOT EXISTS going (
    dvizh_id INTEGER,
    user_id  INTEGER,
    UNIQUE(dvizh_id, user_id)
);

-- raw posts that couldn't be normalized (LLM outage) — retried later so an
-- outage never silently loses events
CREATE TABLE IF NOT EXISTS deadletter (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_text   TEXT,
    source     TEXT,
    source_url TEXT,
    post_date  TEXT,
    media_path TEXT,
    tries      INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now'))
);

-- every approve/reject you make — the bot learns your taste from this
CREATE TABLE IF NOT EXISTS decisions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id   INTEGER,
    label      INTEGER,        -- 1 = approved/published, 0 = rejected
    source     TEXT,
    category   TEXT,
    is_grand   INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now'))
);

-- a hit on a t.me/<bot>?start=ref_<tag> deep-link — lets an ad/cross-promo
-- placement be measured (which tag drove how many bot opens), since Telegram
-- gives no join-source data for a plain channel link
CREATE TABLE IF NOT EXISTS referrals (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    tag        TEXT,
    user_id    INTEGER,
    created_at TEXT DEFAULT (datetime('now'))
);
-- who pressed "пойду"/"собраться" на движ
CREATE TABLE IF NOT EXISTS subscriptions (
    user_id  INTEGER,
    category TEXT,
    UNIQUE(user_id, category)
);

-- personal reminders ("remind me 2h before an event")
CREATE TABLE IF NOT EXISTS reminders (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    event_id   INTEGER NOT NULL,
    remind_at  TEXT NOT NULL,
    sent       INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE(user_id, event_id)
);
"""

# Columns added after the first release
_MIGRATIONS = [
    ("official_chat_announcement", "INTEGER DEFAULT 0"),
    ("is_grand", "INTEGER DEFAULT 0"),
    ("is_premium", "INTEGER DEFAULT 0"),
    ("carded", "INTEGER DEFAULT 0"),
    ("generated_cover", "TEXT"),
    ("post_msg_id", "INTEGER"),
    ("source_url", "TEXT"),
    ("venue_link", "TEXT"),
    ("lat", "TEXT"),
    ("lon", "TEXT"),
    ("price", "TEXT"),
    ("reg_info", "TEXT"),
    ("reg_contact", "TEXT"),
    ("date_end", "TEXT"),
    ("views", "INTEGER"),
    ("forwards", "INTEGER"),
    ("reg_deadline", "TEXT"),
    ("qa_checked", "INTEGER DEFAULT 0"),
    ("posted_at", "TEXT"),  # real send timestamp — post_at is only ever the PLANNED
    # slot and is never rewritten once a post actually goes out. A real-time
    # publish throttle (scheduler_worker's ≤1-per-150min gate) can let a
    # backlog of "due" events drain out hours or even a day later than their
    # post_at said — post_at then silently disagrees with reality. Anything
    # that needs "which calendar day did this ACTUALLY post" (e.g. a per-day
    # topic cap re-check at publish time) must use posted_at, not post_at.
]


def _conn():
    c = sqlite3.connect(DB_PATH, timeout=15.0)
    c.row_factory = sqlite3.Row
    return c


def init() -> None:
    with closing(_conn()) as c:
        c.execute("PRAGMA journal_mode=WAL;")
        c.executescript(SCHEMA)  # SCHEMA has multiple statements (events + meta …)
        have = {r[1] for r in c.execute("PRAGMA table_info(events)")}
        for col, ddl in _MIGRATIONS:
            if col not in have:
                c.execute(f"ALTER TABLE events ADD COLUMN {col} {ddl}")
        
        # specific migration for deadletter
        have_dl = {r[1] for r in c.execute("PRAGMA table_info(deadletter)")}
        if "media_path" not in have_dl:
            c.execute("ALTER TABLE deadletter ADD COLUMN media_path TEXT")
        if "official_chat_announcement" not in have_dl:
            c.execute("ALTER TABLE deadletter ADD COLUMN official_chat_announcement INTEGER DEFAULT 0")

        # indexes for frequent scheduler / dedup / board lookups
        c.executescript("""
            CREATE INDEX IF NOT EXISTS idx_events_status_post_at ON events(status, post_at);
            CREATE INDEX IF NOT EXISTS idx_events_status_date ON events(status, date, date_end);
            CREATE INDEX IF NOT EXISTS idx_events_status_posted_at ON events(status, posted_at);
            CREATE INDEX IF NOT EXISTS idx_events_source_url ON events(source_url);
            CREATE INDEX IF NOT EXISTS idx_dvizhi_event_id ON dvizhi(event_id);
            CREATE INDEX IF NOT EXISTS idx_dvizhi_channel_msg_id ON dvizhi(channel_msg_id);
            CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(sent, remind_at);
        """)
        c.commit()


def exists(dedup_hash: str) -> bool:
    with closing(_conn()) as c:
        row = c.execute(
            "SELECT 1 FROM events WHERE dedup_hash = ?", (dedup_hash,)
        ).fetchone()
        return row is not None


def insert_pending(ev: dict) -> int:
    """Insert a normalized event. Returns the new row id, or -1 on dedup clash
    or when the source is on the BLOCKED_SOURCES list. An identical session
    from the same announcement stays deduplicated after rejection as well."""
    from config import is_blocked_source
    ev["source"] = (ev.get("source") or "").lstrip("@")  # one spelling per channel
    if is_blocked_source(ev.get("source")):
        return -1
    with closing(_conn()) as c:
        try:
            if ev.get("source_url") and ev.get("title"):
                c.execute("BEGIN IMMEDIATE")
                rows = c.execute(
                    """SELECT title FROM events WHERE source_url = ? COLLATE NOCASE
                       AND date IS ? AND coalesce(time, '') = ?""",
                    (ev["source_url"], ev.get("date"), ev.get("time") or ""),
                )
                title = " ".join(ev["title"].casefold().split())
                if title and any(" ".join((row["title"] or "").casefold().split()) == title for row in rows):
                    return -1
            cur = c.execute(
                """INSERT INTO events
                   (dedup_hash, source, raw_text, title, category,
                    date, date_end, time, place, url, venue_link, source_url,
                    price, reg_info, reg_contact, reg_deadline,
                    summary, headline, body, media_path, post_at, is_grand, official_chat_announcement)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ev["dedup_hash"], ev["source"], ev["raw_text"], ev["title"],
                    ev["category"], ev["date"], ev.get("date_end"), ev["time"], ev["place"],
                    ev["url"], ev.get("venue_link"), ev.get("source_url"),
                    ev.get("price"), ev.get("reg_info"), ev.get("reg_contact"), ev.get("reg_deadline"),
                    ev["summary"], ev.get("headline"), ev.get("body"),
                    ev.get("media_path"), ev.get("post_at"), int(ev.get("is_grand") or 0),
                    int(bool(ev.get("official_chat_announcement"))),
                ),
            )
            c.commit()
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return -1

# --- subscriptions ----------------------------------------------------------

def toggle_subscription(user_id: int, category: str) -> bool:
    """Toggle a category subscription for a user. Returns True if now subscribed, False if removed."""
    with closing(_conn()) as c:
        row = c.execute("SELECT 1 FROM subscriptions WHERE user_id=? AND category=?", (user_id, category)).fetchone()
        if row:
            c.execute("DELETE FROM subscriptions WHERE user_id=? AND category=?", (user_id, category))
            c.commit()
            return False
        else:
            c.execute("INSERT INTO subscriptions (user_id, category) VALUES (?, ?)", (user_id, category))
            c.commit()
            return True

def get_user_subs(user_id: int) -> list:
    with closing(_conn()) as c:
        rows = c.execute("SELECT category FROM subscriptions WHERE user_id=?", (user_id,)).fetchall()
        return [r["category"] for r in rows]

def get_users_for_category(category: str) -> list:
    with closing(_conn()) as c:
        rows = c.execute("SELECT user_id FROM subscriptions WHERE category=?", (category,)).fetchall()
        return [r["user_id"] for r in rows]


# --- personal reminders -----------------------------------------------------

def add_reminder(user_id: int, event_id: int, remind_at_iso: str) -> bool:
    """Create a reminder for (user_id, event_id). Returns True if newly added, False if already set."""
    with closing(_conn()) as c:
        try:
            c.execute(
                "INSERT INTO reminders (user_id, event_id, remind_at, sent) VALUES (?, ?, ?, 0)",
                (user_id, event_id, remind_at_iso),
            )
            c.commit()
            return True
        except sqlite3.IntegrityError:
            return False


def remove_reminder(user_id: int, event_id: int) -> None:
    with closing(_conn()) as c:
        c.execute("DELETE FROM reminders WHERE user_id = ? AND event_id = ?", (user_id, event_id))
        c.commit()


def user_reminders(user_id: int) -> set[int]:
    with closing(_conn()) as c:
        rows = c.execute(
            "SELECT event_id FROM reminders WHERE user_id = ? AND sent = 0",
            (user_id,),
        ).fetchall()
        return {r["event_id"] for r in rows}


def user_reminders_detailed(user_id: int) -> list[dict]:
    with closing(_conn()) as c:
        rows = c.execute(
            """SELECT r.id AS reminder_id, r.event_id, r.remind_at,
                      e.title, e.headline, e.date, e.date_end, e.time, e.place, e.category
               FROM reminders r
               JOIN events e ON e.id = r.event_id
               WHERE r.user_id = ? AND r.sent = 0
               ORDER BY r.remind_at LIMIT 30""",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def due_reminders(now_iso: str) -> list[dict]:
    with closing(_conn()) as c:
        rows = c.execute(
            """SELECT r.id AS reminder_id, r.user_id, r.event_id, r.remind_at,
                      e.title, e.headline, e.date, e.date_end, e.time, e.place,
                      e.category, e.post_msg_id, e.source_url, e.url, e.status
               FROM reminders r
               JOIN events e ON e.id = r.event_id
               WHERE r.sent = 0 AND r.remind_at <= ?
               ORDER BY r.remind_at LIMIT 100""",
            (now_iso,),
        ).fetchall()
        return [dict(r) for r in rows]


def mark_reminder_sent(reminder_id: int) -> None:
    with closing(_conn()) as c:
        c.execute("UPDATE reminders SET sent = 1 WHERE id = ?", (reminder_id,))
        c.commit()


def search_upcoming(query: str, limit: int = 15) -> list[dict]:
    """Case-insensitive substring search across upcoming events (for private bot search)."""
    q = (query or "").strip().casefold()
    if not q:
        return []
    out = []
    for ev in upcoming(limit=400, days=21):
        hay = " ".join(
            str(ev.get(k) or "") for k in ("headline", "title", "place", "category", "summary", "price")
        ).casefold()
        if q in hay:
            out.append(ev)
            if len(out) >= limit:
                break
    return out


def add_referral(tag: str, user_id: int) -> None:
    with closing(_conn()) as c:
        c.execute("INSERT INTO referrals (tag, user_id) VALUES (?, ?)", (tag, user_id))
        c.commit()


def referral_counts() -> list:
    """[{tag, hits, unique_users}], busiest first."""
    with closing(_conn()) as c:
        rows = c.execute(
            """SELECT tag, COUNT(*) AS hits, COUNT(DISTINCT user_id) AS uniq
               FROM referrals GROUP BY tag ORDER BY hits DESC"""
        ).fetchall()
        return [dict(r) for r in rows]


def posted_recent(days: int = 14) -> list:
    """Posted events (with a channel message) from the last N days — the
    window the views/forwards worker keeps refreshing (older posts' view
    counts have long since settled, not worth polling forever)."""
    with closing(_conn()) as c:
        rows = c.execute(
            """SELECT * FROM events WHERE status = 'posted' AND post_msg_id IS NOT NULL
               AND created_at >= datetime('now', ?) ORDER BY id DESC""",
            (f"-{days} days",),
        ).fetchall()
        return [dict(r) for r in rows]


def set_stats(event_id: int, views: int | None, forwards: int | None) -> None:
    with closing(_conn()) as c:
        c.execute("UPDATE events SET views = ?, forwards = ? WHERE id = ?",
                  (views, forwards, event_id))
        c.commit()


def events_with_media(limit: int = 200) -> list:
    """Recent events that have a saved photo, any status — used to borrow a
    picture for a split-out event from a multi-event digest post (one shared
    photo, several unrelated events) by finding a similar past occurrence."""
    with closing(_conn()) as c:
        rows = c.execute(
            "SELECT * FROM events WHERE media_path IS NOT NULL AND media_path != '' "
            "ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


def events_on_date(d: str) -> list:
    """All non-rejected events on a given date — used for fuzzy dedup."""
    with closing(_conn()) as c:
        rows = c.execute(
            "SELECT * FROM events WHERE date = ? AND status != 'rejected'", (d,)
        ).fetchall()
        return [dict(r) for r in rows]


def events_overlapping(date_start: str, date_end: str | None = None) -> list:
    """Non-rejected events whose [date, date_end] span intersects the given
    range. Unlike events_on_date (exact match), this catches a multi-day event
    reported with a different perceived start date by another source — the
    real dedup case an exact match on `date` misses entirely."""
    end = date_end or date_start
    with closing(_conn()) as c:
        rows = c.execute(
            """SELECT * FROM events WHERE status != 'rejected'
               AND date <= ? AND coalesce(date_end, date) >= ?""",
            (end, date_start),
        ).fetchall()
        return [dict(r) for r in rows]


def list_pending(limit: int = 30) -> list:
    """The full moderation queue: status='pending', whether autopilot already
    gave it a post_at or it's genuinely unresolved (no date / a snoozed grand).
    Everything here is still editable/rejectable via its card. Callers that
    want ONLY the genuinely-unresolved subset should filter `post_at is None`
    themselves (e.g. the AI assistant's "show_pending" does this)."""
    with closing(_conn()) as c:
        rows = c.execute(
            "SELECT * FROM events WHERE status = 'pending' ORDER BY post_at LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def list_uncarded(limit: int = 50) -> list:
    """Pending events whose moderation card wasn't sent yet (e.g. a restart hit
    between insert and card) — re-carded on startup so none are silently stuck."""
    with closing(_conn()) as c:
        rows = c.execute(
            "SELECT * FROM events WHERE status = 'pending' AND COALESCE(carded,0) = 0 "
            "ORDER BY id LIMIT ?", (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def mark_carded(event_id: int) -> None:
    with closing(_conn()) as c, c:
        c.execute("UPDATE events SET carded = 1 WHERE id = ?", (event_id,))


def has_other_session(ev: dict) -> bool:
    """One announcement produced the same event at multiple start times."""
    if not ev.get("source_url") or not ev.get("title"):
        return False
    with closing(_conn()) as c:
        return c.execute(
            """SELECT 1 FROM events WHERE source_url = ? AND title = ? COLLATE NOCASE
               AND date IS NOT NULL AND (date != ? OR (time != '' AND time != ?)) LIMIT 1""",
            (ev["source_url"], ev["title"], ev.get("date"), ev.get("time") or None),
        ).fetchone() is not None


# --- dead-letter (events that hit an LLM outage) ----------------------------

def deadletter_add(raw_text: str, source: str, source_url: str, post_date: str, media_path: str = None,
                   *, official_chat_announcement: bool = False) -> None:
    with closing(_conn()) as c:
        c.execute(
            """INSERT INTO deadletter (raw_text, source, source_url, post_date, media_path, official_chat_announcement)
               VALUES (?,?,?,?,?,?)""",
            (raw_text, source, source_url, post_date, media_path, int(official_chat_announcement)),
        )
        c.commit()


def deadletter_all(limit: int = 40) -> list:
    with closing(_conn()) as c:
        rows = c.execute("SELECT * FROM deadletter WHERE COALESCE(tries,0) < 5 ORDER BY id LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def deadletter_delete(dl_id: int) -> None:
    with closing(_conn()) as c:
        c.execute("DELETE FROM deadletter WHERE id = ?", (dl_id,))
        c.commit()


def deadletter_bump(dl_id: int) -> None:
    with closing(_conn()) as c:
        c.execute("UPDATE deadletter SET tries = tries + 1 WHERE id = ?", (dl_id,))
        c.commit()


def deadletter_hold(dl_id: int) -> None:
    with closing(_conn()) as c, c:
        c.execute("UPDATE deadletter SET tries = 5 WHERE id = ?", (dl_id,))


def deadletter_count() -> int:
    with closing(_conn()) as c:
        return c.execute("SELECT COUNT(*) FROM deadletter").fetchone()[0]


def counts() -> dict:
    """Quick status snapshot for the daily heartbeat."""
    with closing(_conn()) as c:
        def n(q):
            return c.execute(q).fetchone()[0]
        return {
            "pending": n("SELECT COUNT(*) FROM events WHERE status='pending'"),
            "scheduled": n("SELECT COUNT(*) FROM events WHERE status='scheduled'"),
            "posted": n("SELECT COUNT(*) FROM events WHERE status='posted'"),
            "deadletter": n("SELECT COUNT(*) FROM deadletter"),
        }


def list_active(limit: int = 100) -> list:
    """Upcoming events in any live state (pending/scheduled/posted), dated
    today onward — the catalog the AI assistant resolves user requests against."""
    with closing(_conn()) as c:
        rows = c.execute(
            """SELECT * FROM events
               WHERE status IN ('pending','scheduled','posted')
                 AND (date IS NULL OR coalesce(nullif(date_end, ''), date) >= date('now', ?))
               ORDER BY status, date, time LIMIT ?""",
            (f"{TZ_OFFSET_HOURS:+d} hours", limit),
        ).fetchall()
        return [dict(r) for r in rows]


def list_scheduled_posts(limit: int = 300) -> list:
    """Every pending/scheduled row with a post_at, regardless of the EVENT's
    own date — a post_at is a real, already-claimed slot on the publish
    timeline whether or not the event it announces has itself passed (e.g. a
    dead-letter recovery for a stale post). scheduling.py's collision helpers
    (_taken_slots/_taken_categories/_taken_places/_place_day_counts) must use
    this instead of list_active(), whose `date >= today` filter is meant for
    the user-facing catalog and silently hides such rows — which is exactly
    what let two unrelated events both land on the same slot (real incident
    2026-09-07: a stale-dated recovered event was invisible to list_active,
    so nothing blocked a second event from being scheduled onto its slot)."""
    with closing(_conn()) as c:
        rows = c.execute(
            """SELECT * FROM events
               WHERE status IN ('pending','scheduled') AND post_at IS NOT NULL
               ORDER BY post_at LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def full_plan_for_date(target_date: str) -> list:
    """Every non-rejected, already-composed event for target_date, regardless
    of whether ITS OWN channel post has fired yet — the evening preview needs
    tomorrow's full plan ahead of time (to hand-make a poster image before
    the day starts), not just what's already individually published."""
    with closing(_conn()) as c:
        rows = c.execute(
            """SELECT * FROM events
               WHERE status IN ('pending','scheduled','posted')
                 AND date <= ? AND COALESCE(NULLIF(date_end,''), date) >= ?
                 AND coalesce(place, '') != ''
                 AND (headline IS NOT NULL OR title IS NOT NULL)
               ORDER BY time""",
            (target_date, target_date),
        ).fetchall()
        return [dict(r) for r in rows]


def list_for_qa(posted_cutoff_iso: str, limit: int = 30) -> list:
    """Recent live posts that have not passed the publication quality check."""
    with closing(_conn()) as c:
        rows = c.execute(
            """SELECT * FROM events
               WHERE qa_checked = 0
                 AND headline IS NOT NULL AND body IS NOT NULL
                 AND status = 'posted' AND coalesce(posted_at, post_at) >= ?
               ORDER BY id
               LIMIT ?""",
            (posted_cutoff_iso, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def mark_qa_checked(event_id: int) -> None:
    with closing(_conn()) as c:
        c.execute("UPDATE events SET qa_checked = 1 WHERE id = ?", (event_id,))
        c.commit()


def posted_events_ended_before(cutoff_date: str) -> list:
    """status='posted' events whose effective end (date_end if set, else date)
    is strictly before `cutoff_date` (YYYY-MM-DD) — the channel-post cleanup
    job's candidates. Requires a real post_msg_id since there's nothing to
    delete otherwise.

    Most-recently-ended first: Telegram silently refuses to let a BOT delete
    a channel message past some undocumented age (confirmed — a ~40-day-old
    post fails every time, a same-day one deletes fine) regardless of admin
    rights. Oldest-first would mean the same permanently-stuck batch blocks
    every hourly run forever; newest-first at least keeps deleting whatever
    is still within that window while the truly old backlog just sits there."""
    with closing(_conn()) as c:
        rows = c.execute(
            """SELECT * FROM events
               WHERE status = 'posted'
                 AND post_msg_id IS NOT NULL
                 AND date IS NOT NULL
                 AND COALESCE(NULLIF(date_end, ''), date) < ?
               ORDER BY COALESCE(NULLIF(date_end, ''), date) DESC""",
            (cutoff_date,),
        ).fetchall()
        return [dict(r) for r in rows]


def set_post_at(event_id: int, post_at_iso: str) -> None:
    with closing(_conn()) as c:
        c.execute("UPDATE events SET post_at = ? WHERE id = ?", (post_at_iso, event_id))
        c.commit()


def schedule_event(event_id: int, post_at_iso: str) -> bool:
    with closing(_conn()) as c, c:
        result = c.execute(
            "UPDATE events SET post_at=?, status='scheduled' WHERE id=? AND status IN ('pending','scheduled')",
            (post_at_iso, event_id),
        )
        return result.rowcount == 1


def swap_post_slots(first_id: int, second_id: int) -> bool:
    if first_id == second_id:
        return False
    with closing(_conn()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        rows = c.execute(
            "SELECT id, post_at FROM events WHERE id IN (?,?) AND status IN ('pending','scheduled') AND post_at IS NOT NULL",
            (first_id, second_id),
        ).fetchall()
        if len(rows) != 2:
            return False
        first, second = rows
        c.executemany("UPDATE events SET post_at=? WHERE id=?", ((first["post_at"], second["id"]),
                                                                (second["post_at"], first["id"])))
        return True


def set_post_msg_id(event_id: int, msg_id: int) -> None:
    with closing(_conn()) as c:
        c.execute("UPDATE events SET post_msg_id = ? WHERE id = ?", (msg_id, event_id))
        c.commit()


def mark_published(event_id: int, msg_id: int, posted_at: str) -> None:
    with closing(_conn()) as c, c:
        c.execute(
            "UPDATE events SET status='posted', post_msg_id=?, posted_at=? WHERE id=?",
            (msg_id, posted_at, event_id),
        )


def set_posted_at(event_id: int, posted_at_iso: str) -> None:
    with closing(_conn()) as c:
        c.execute("UPDATE events SET posted_at = ? WHERE id = ?", (posted_at_iso, event_id))
        c.commit()


def count_posted_on_local_day(local_day: str, tz_offset_hours: int) -> int:
    """How many events were really sent on the given local calendar day
    (by posted_at, not the planned post_at)."""
    from datetime import date, datetime, timedelta
    try:
        d = date.fromisoformat(local_day)
        lo = (d - timedelta(days=1)).isoformat()
        hi = (d + timedelta(days=2)).isoformat()
    except ValueError:
        return 0
    with closing(_conn()) as c:
        rows = c.execute(
            "SELECT posted_at FROM events WHERE status = 'posted' "
            "AND posted_at IS NOT NULL AND posted_at >= ? AND posted_at < ?",
            (lo, hi),
        ).fetchall()
    n = 0
    for r in rows:
        try:
            if (datetime.fromisoformat(r["posted_at"]) + timedelta(hours=tz_offset_hours)).date().isoformat() == local_day:
                n += 1
        except Exception:
            pass
    return n


def claim_posting(event_id: int) -> bool:
    """Atomically take an event for publishing (pending/scheduled -> posting).
    True for exactly one caller: a second publish attempt of the same event, or a
    retry after a crash between sending and recording, cannot post it twice."""
    with closing(_conn()) as c:
        cur = c.execute("UPDATE events SET status = 'posting' WHERE id = ? "
                        "AND status IN ('pending', 'scheduled')", (event_id,))
        c.commit()
        return cur.rowcount == 1


def reject_past(local_today: str) -> int:
    """Queued events whose (end) date is before today: nothing left to announce."""
    with closing(_conn()) as c:
        cur = c.execute("UPDATE events SET status = 'rejected' WHERE status IN ('pending', 'scheduled') "
                        "AND coalesce(date_end, date) < ?", (local_today,))
        c.commit()
        return cur.rowcount


def stuck_posting() -> list:
    with closing(_conn()) as c:
        return [dict(r) for r in c.execute("SELECT id, title FROM events WHERE status = 'posting'").fetchall()]


def get(event_id: int) -> dict | None:
    with closing(_conn()) as c:
        row = c.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        return dict(row) if row else None


def set_status(event_id: int, status: str) -> None:
    with closing(_conn()) as c:
        c.execute("UPDATE events SET status = ? WHERE id = ?", (status, event_id))
        c.commit()

def toggle_premium(event_id: int) -> bool:
    """Toggles the is_premium status of an event and returns the new state."""
    with closing(_conn()) as c:
        ev = c.execute("SELECT is_premium FROM events WHERE id=?", (event_id,)).fetchone()
        if not ev:
            return False
        new_state = 0 if ev["is_premium"] else 1
        c.execute("UPDATE events SET is_premium = ? WHERE id = ?", (new_state, event_id))
        c.commit()
        return bool(new_state)


def update_text(event_id: int, headline: str, body: str) -> None:
    with closing(_conn()) as c:
        c.execute(
            "UPDATE events SET headline = ?, body = ? WHERE id = ?",
            (headline, body, event_id),
        )
        c.commit()


_UPDATABLE = {"title", "category", "date", "date_end", "time", "place", "url", "raw_text", "official_chat_announcement",
              "venue_link", "source_url", "price", "reg_info", "reg_contact",
              "summary", "headline", "body", "media_path", "is_grand", "is_premium", "lat", "lon", "qa_checked"}


def attach_generated_cover(event_id: int, path: str) -> bool:
    with closing(_conn()) as c, c:
        cur = c.execute(
            """UPDATE events SET media_path = ?, generated_cover = ?
               WHERE id = ? AND status IN ('pending','scheduled')
                 AND coalesce(media_path,'') = ''""",
            (path, path, event_id),
        )
        return cur.rowcount == 1


def update_event(event_id: int, **fields) -> None:
    """Patch selected columns (used to enrich/merge a duplicate from another source)."""
    fields = {k: v for k, v in fields.items() if k in _UPDATABLE}
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    with closing(_conn()) as c:
        c.execute(f"UPDATE events SET {cols} WHERE id = ?", (*fields.values(), event_id))
        c.commit()


# --- taste: learn from approve/reject decisions -----------------------------

def record_decision(ev: dict, label: int) -> None:
    with closing(_conn()) as c:
        c.execute(
            "INSERT INTO decisions (event_id, label, source, category, is_grand) "
            "VALUES (?,?,?,?,?)",
            (ev.get("id"), int(label), ev.get("source"), ev.get("category"),
             int(ev.get("is_grand") or 0)),
        )
        c.commit()


def decision_stats() -> dict:
    """Approve/reject counts overall and per source/category, for taste scoring."""
    out = {"overall": [0, 0], "source": {}, "category": {}}
    with closing(_conn()) as c:
        for row in c.execute("SELECT label, source, category FROM decisions"):
            lbl = 0 if row["label"] == 0 else 1
            out["overall"][lbl] += 1
            for dim, key in (("source", row["source"]), ("category", row["category"])):
                if key:
                    out[dim].setdefault(key, [0, 0])[lbl] += 1
    return out


def due_for_posting(now_iso: str) -> list:
    """Pending events whose auto-publish deadline has passed."""
    with closing(_conn()) as c:
        rows = c.execute(
            """SELECT * FROM events
               WHERE status = 'pending' AND COALESCE(carded,0) = 1
                 AND post_at IS NOT NULL AND post_at <= ?
               ORDER BY post_at""",
            (now_iso,),
        ).fetchall()
        return [dict(r) for r in rows]


def due_scheduled(now_iso: str) -> list:
    """User-scheduled events whose chosen time has arrived (honored exactly:
    scheduler publishes these ignoring quiet hours / throttle)."""
    with closing(_conn()) as c:
        rows = c.execute(
            """SELECT * FROM events
               WHERE status = 'scheduled' AND post_at IS NOT NULL AND post_at <= ?
               ORDER BY post_at""",
            (now_iso,),
        ).fetchall()
        return [dict(r) for r in rows]


# --- движи / RSVP -----------------------------------------------------------

def create_dvizh(d: dict) -> int:
    with closing(_conn()) as c:
        cur = c.execute(
            """INSERT INTO dvizhi
               (event_id, organizer_id, title, date, time, place, headline, body,
                status, channel_msg_id)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (d.get("event_id"), d.get("organizer_id"), d.get("title"), d.get("date"),
             d.get("time"), d.get("place"), d.get("headline"), d.get("body"),
             d.get("status", "pending"), d.get("channel_msg_id")),
        )
        c.commit()
        return cur.lastrowid


def get_dvizh(dvizh_id: int) -> dict | None:
    with closing(_conn()) as c:
        row = c.execute("SELECT * FROM dvizhi WHERE id = ?", (dvizh_id,)).fetchone()
        return dict(row) if row else None


def load_board_post_ids(events: list[dict]) -> None:
    """Resolve legacy post IDs in one read for a batch of public entries."""
    rows = [ev for ev in events if ev.get("id") and not ev.get("post_msg_id")]
    if not rows:
        return
    ids = tuple(ev["id"] for ev in rows)
    placeholders = ",".join("?" for _ in ids)
    with closing(_conn()) as c:
        posts = c.execute(
            f"""SELECT event_id, channel_msg_id FROM dvizhi
                WHERE event_id IN ({placeholders}) ORDER BY id""", ids,
        )
        by_event = {}
        for post in posts:
            by_event.setdefault(post["event_id"], post["channel_msg_id"])
    for ev in rows:
        ev["board_post_id"] = by_event.get(ev["id"])


def dvizh_for_event(event_id: int) -> dict | None:
    with closing(_conn()) as c:
        row = c.execute(
            "SELECT * FROM dvizhi WHERE event_id = ? LIMIT 1", (event_id,)
        ).fetchone()
        return dict(row) if row else None


def dvizh_by_topic(topic_id: int) -> dict | None:
    with closing(_conn()) as c:
        row = c.execute(
            "SELECT * FROM dvizhi WHERE topic_id = ? LIMIT 1", (topic_id,)
        ).fetchone()
        return dict(row) if row else None


def dvizh_by_channel_msg(msg_id: int) -> dict | None:
    """The dvizh row backing a given channel post — used to resolve a comment
    (via its thread root's fwd_from.channel_post) back to the event/dvizh it's
    replying about, without needing an inline button on the post itself."""
    with closing(_conn()) as c:
        row = c.execute(
            "SELECT * FROM dvizhi WHERE channel_msg_id = ? LIMIT 1", (msg_id,)
        ).fetchone()
        return dict(row) if row else None


def dvizhi_ended_before(cutoff_date: str) -> list:
    """published движ posts whose date is strictly before `cutoff_date`
    (YYYY-MM-DD) — cleanup_worker's second sweep. dvizhi is a separate table
    from events (organizer-proposed gatherings, /dvizh) with its own
    channel_msg_id, so events-only cleanup (posted_events_ended_before) never
    touched these — found 2026-08-29 as the reason old channel posts kept
    surviving even after the events-table cleanup ran clean (242 dvizhi rows
    with a channel_msg_id, none of them ever archived)."""
    with closing(_conn()) as c:
        rows = c.execute(
            # a движ copies only the START date of its event: a festival that runs until
            # January must not be deleted from the channel two minutes after it was posted
            """SELECT d.* FROM dvizhi d LEFT JOIN events e ON e.id = d.event_id
               WHERE d.status = 'published'
                 AND d.channel_msg_id IS NOT NULL
                 AND d.date IS NOT NULL
                 AND coalesce(nullif(e.date_end, ''), e.date, d.date) < ?
               ORDER BY d.date DESC""",
            (cutoff_date,),
        ).fetchall()
        return [dict(r) for r in rows]


def dvizh_set_status(dvizh_id: int, status: str) -> None:
    with closing(_conn()) as c:
        c.execute("UPDATE dvizhi SET status = ? WHERE id = ?", (status, dvizh_id))
        c.commit()


def users_interested_in_category(category: str, exclude_dvizh_id: int) -> list:
    """Users who've RSVP'd ('+') to a past gathering in this category — an
    inferred-interest signal distinct from (and meant to be filtered against)
    the explicit /subs category list, so cross-promotion doesn't double-ping
    someone who already got the normal publish-time notification."""
    with closing(_conn()) as c:
        rows = c.execute(
            """SELECT DISTINCT g.user_id FROM going g
               JOIN dvizhi d ON g.dvizh_id = d.id
               JOIN events e ON d.event_id = e.id
               WHERE e.category = ? AND g.dvizh_id != ?""",
            (category, exclude_dvizh_id),
        ).fetchall()
        return [r["user_id"] for r in rows]


_DVIZH_UPDATABLE = {"event_id", "organizer_id", "title", "date", "time", "place",
                    "headline", "body", "topic_id", "channel_msg_id", "status"}


def update_dvizh(dvizh_id: int, **fields) -> None:
    fields = {k: v for k, v in fields.items() if k in _DVIZH_UPDATABLE}
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    with closing(_conn()) as c:
        c.execute(f"UPDATE dvizhi SET {cols} WHERE id = ?",
                  (*fields.values(), dvizh_id))
        c.commit()


def add_going(dvizh_id: int, user_id: int) -> bool:
    """Returns True if this is a new RSVP (not a duplicate press)."""
    with closing(_conn()) as c:
        try:
            c.execute("INSERT INTO going (dvizh_id, user_id) VALUES (?, ?)",
                      (dvizh_id, user_id))
            c.commit()
            return True
        except sqlite3.IntegrityError:
            return False


def going_count(dvizh_id: int) -> int:
    with closing(_conn()) as c:
        return c.execute("SELECT COUNT(*) FROM going WHERE dvizh_id = ?",
                         (dvizh_id,)).fetchone()[0]


def going_users(dvizh_id: int) -> list:
    with closing(_conn()) as c:
        rows = c.execute("SELECT user_id FROM going WHERE dvizh_id = ?",
                         (dvizh_id,)).fetchall()
        return [r["user_id"] for r in rows]


def set_telegram_source_kind(source: str, *, broadcast: bool) -> None:
    key = f"telegram_source:{source.lstrip('@').casefold()}"
    kind = "channel" if broadcast else "chat"
    if get_meta(key) != kind:
        set_meta(key, kind)


def telegram_source_kind(ev: dict) -> str | None:
    source = (ev.get("source") or "").lstrip("@").casefold()
    return get_meta(f"telegram_source:{source}") if source else None


def board_only_source(ev: dict) -> bool:
    kind = telegram_source_kind(ev)
    if kind:
        return kind == "chat" and not ev.get("official_chat_announcement")
    url = (ev.get("source_url") or "").lower()
    return url.startswith(("https://t.me/", "http://t.me/", "https://telegra.ph/", "tg://"))


def get_meta(key: str) -> str | None:
    with closing(_conn()) as c:
        row = c.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def set_meta(key: str, value: str) -> None:
    with closing(_conn()) as c:
        c.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        c.commit()


def del_meta(key: str) -> None:
    with closing(_conn()) as c:
        c.execute("DELETE FROM meta WHERE key = ?", (key,))
        c.commit()


# --- pending first-comments (survive restarts) ------------------------------
# The bot posts a channel post, then must reply to that post's auto-forward in
# the linked discussion group with a "seed" first comment. The forward can land
# minutes later — often after the service has restarted (it cycles often for
# auto-join) — so the queued text lives in the DB, not just memory.
def seed_recent():
    """Last 15 delivered comments, newest first, independent of post cleanup."""
    with closing(_conn()) as c:
        return [r["value"] for r in c.execute(
            "SELECT value FROM meta WHERE key GLOB 'sent_seed:*' ORDER BY rowid DESC LIMIT 15")]


def seed_remember(channel_post_id, text):
    with closing(_conn()) as c, c:
        c.execute("INSERT OR IGNORE INTO meta(key,value) VALUES (?,?)",
                  (f"sent_seed:{int(channel_post_id)}", text))
        c.execute("DELETE FROM meta WHERE rowid IN (SELECT rowid FROM meta "
                  "WHERE key GLOB 'sent_seed:*' ORDER BY rowid DESC LIMIT -1 OFFSET 15)")


def seed_add(channel_post_id: int, text: str) -> None:
    set_meta(f"seed:{int(channel_post_id)}", text)


def seed_take(channel_post_id: int) -> str | None:
    """Return and consume the queued first comment for a channel post, if any."""
    key = f"seed:{int(channel_post_id)}"
    with closing(_conn()) as c, c:
        row = c.execute("DELETE FROM meta WHERE key = ? RETURNING value", (key,)).fetchone()
        return row["value"] if row else None


def upcoming(limit: int = 50, days: int | None = None, *, start_date: str | None = None) -> list:
    """Events dated today..today+days (or unbounded), for the digest board.

    Includes 'pending'/'scheduled' alongside 'posted' (not just already-posted)
    so the always-current board stays complete even when POST_MIN_INTERVAL_MIN
    throttles how often individual events get their own channel post+notify —
    2026-08-29: cutting post cadence to fight notification overload must not
    also thin out the one place that's supposed to show everything found.
    render._digest_link() already falls back to source_url when a row has no
    post_msg_id yet, so unposted rows still render a clickable link.
    """
    if start_date is not None:
        with closing(_conn()) as c:
            rows = c.execute(
                """SELECT * FROM events WHERE status IN ('pending','scheduled','posted')
                   AND coalesce(place, '') != '' AND coalesce(nullif(date_end, ''), date) >= ?
                   AND (? IS NULL OR date <= date(?, ?)) ORDER BY date, time, id LIMIT ?""",
                (start_date, days, start_date, f"+{days or 0} days", limit),
            ).fetchall()
            return [dict(r) for r in rows]
    with closing(_conn()) as c:
        tz = f"{TZ_OFFSET_HOURS:+d} hours"
        if days is not None:
            rows = c.execute(
                """SELECT * FROM events
                   WHERE status IN ('pending', 'scheduled', 'posted')
                     AND date IS NOT NULL
                     AND coalesce(place, '') != ''
                     AND coalesce(nullif(date_end, ''), date) >= date('now', ?)
                     AND date <= date('now', ?, ?)
                   ORDER BY date, time
                   LIMIT ?""",
                (tz, tz, f"+{days} days", limit),
            ).fetchall()
        else:
            rows = c.execute(
                """SELECT * FROM events
                   WHERE status IN ('pending', 'scheduled', 'posted')
                     AND date IS NOT NULL
                     AND coalesce(place, '') != ''
                     AND coalesce(nullif(date_end, ''), date) >= date('now', ?)
                   ORDER BY date, time
                   LIMIT ?""",
                (tz, limit),
            ).fetchall()
        return [dict(r) for r in rows]
