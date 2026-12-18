"""
Central configuration. Everything sensitive comes from the environment
(see .env.example); nothing is hard-coded here.
"""

import json
import os
from pathlib import Path

import re

BASE = Path(__file__).parent

# Auto-load .env so `python main.py` picks up secrets without manual exporting.
try:
    from dotenv import load_dotenv
    # override=True: the project's .env wins over any ambient ANTHROPIC_*/TG_* vars
    # already in the shell (e.g. the host's own Anthropic creds), so our proxy
    # key/base_url actually take effect.
    load_dotenv(BASE / ".env", override=True)
except ImportError:
    pass  # fall back to real environment variables


def telethon_proxy():
    """Parse TG_PROXY into Telethon's (type, host, port) tuple, or None.

    Needed where Telegram is throttled/blocked (e.g. RU): Telethon connects
    directly and ignores the system VPN/proxy, so point it at your local proxy,
    e.g. a local VPN's:  TG_PROXY=socks5://127.0.0.1:PORT
    """
    p = os.environ.get("TG_PROXY", "").strip()
    if not p:
        return None
    m = re.match(r"(socks5|socks4|http)://([^:/]+):(\d+)", p)
    if not m:
        return None
    return (m.group(1), m.group(2), int(m.group(3)))

# --- Telegram: the reader (your user account) -------------------------------
# Needed so the userbot can read the private source chats you're a member of.
# Get them at https://my.telegram.org -> API development tools.
API_ID = int(os.environ.get("TG_API_ID", "0"))
API_HASH = os.environ.get("TG_API_HASH", "")

# --- Telegram: the writer (a normal bot from @BotFather) ---------------------
BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")

# Where approved events get published (your public channel).
# Numeric id like -1001234567890, or "@kuda_v_kaliningrade".
PUBLISH_CHANNEL = os.environ.get("TG_PUBLISH_CHANNEL", "")

# Where moderation cards are sent for you to approve/skip.
# Easiest: your own user id (message the bot once so it can DM you), or a
# private "control" group id.
# Numeric ids MUST be int for Telethon (a digit-string is treated as a phone
# number and rejected for bots); keep @usernames as-is.
def _chat_target(raw: str):
    raw = (raw or "").strip()
    if raw.lstrip("-").isdigit():
        return int(raw)
    return raw

MOD_CHAT = _chat_target(os.environ.get("TG_MOD_CHAT", ""))

# Safety switch while debugging the pipeline: redirects every publish target
# (PUBLISH_CHANNEL) to MOD_CHAT instead of the real public channel, so the
# full moderation/compose/schedule/posting flow can run for real without
# anything reaching the public audience. Real incident 2026-09-20: a fresh
# main.py start immediately fired 3 overdue autopilot posts (no taste-model
# history yet -> autopilot skips manual review) straight to @niche_kld.
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
if DRY_RUN:
    PUBLISH_CHANNEL = MOD_CHAT

# Community chat — a supergroup with Topics enabled, bot = admin with "manage
# topics". Coordination threads (движи) are created here. @username or -100… id.
# _chat_target: numeric ids (e.g. "-100...") must be int for Telethon's
# `chats=` event filters, or it tries to resolve them as a phone number and
# crashes for bot accounts ("Cannot get entity by phone number as a bot") —
# hit for real in community.py's `chats=DISCUSSION_CHAT`/`chats=CHAT` handlers
# (2026-08-29, 227 crashes/24h before this fix). @usernames pass through as-is.
CHAT = _chat_target(os.environ.get("TG_CHAT", ""))
# How many "🔥 Пойду" on a channel event before a coordination thread auto-opens.
GATHER_THRESHOLD = int(os.environ.get("GATHER_THRESHOLD", "3"))

# Linked discussion (comments) group id, e.g. -100…  — the bot seeds the first
# comment there by replying to each post's auto-forward. Empty = no seed comment.
DISCUSSION_CHAT = _chat_target(os.environ.get("TG_DISCUSSION", "").strip())

# Public URL of the channel, put as a clickable link at the bottom of every post.
# e.g. https://t.me/kuda_v_kaliningrade
CHANNEL_URL = os.environ.get("TG_CHANNEL_URL", "")
CHANNEL_TITLE = os.environ.get("TG_CHANNEL_TITLE", "Нишевый Калининград")

# Mini App deep link base (e.g. https://t.me/nishevy_kld_bot/map)
BOT_APP_LINK = os.environ.get("TG_BOT_APP_LINK", "https://t.me/nishevy_kld_bot/map")

# --- City (parameterized so the same code runs per-city in a network) -------
# One deployment per city: copy the folder, change these + channel + sources.
CITY = os.environ.get("TG_CITY", "Калининград")
# Aliases used for source discovery (nicknames, region code, latin spelling).
CITY_ALIASES = [
    a.strip() for a in
    os.environ.get("TG_CITY_ALIASES", "Калининград,Кёниг,Кениг,Kenig,39").split(",")
    if a.strip()
]
# Local UTC offset in hours (Kaliningrad=2, Moscow=3, Yekaterinburg=5 …) —
# drives quiet hours, auto-post times and the weekly digest schedule.
TZ_OFFSET_HOURS = int(os.environ.get("TZ_OFFSET_HOURS", "2"))

# Autopilot: complete, non-grand events scoring >= this by taste auto-publish
# (still carded, so you can 🗑 before the slot). Doubtful ones wait for your ✅.
AUTOPILOT_MIN = float(os.environ.get("AUTOPILOT_MIN", "0.66"))
# Max-automation: silently skip "grand"/ticketed events (concerts, theatre) — the
# niche channel never wants them, so don't even card them. Set 0 to card instead.
AUTO_REJECT_GRAND = os.environ.get("AUTO_REJECT_GRAND", "1") not in ("0", "false", "")

# The reader (userbot) only receives posts from chats the account has JOINED.
# So it auto-subscribes to sources it isn't in yet — gently (capped per startup,
# spaced, stops on FloodWait) to keep the account safe. Spreads over restarts.
AUTO_JOIN = os.environ.get("AUTO_JOIN", "1") not in ("0", "false", "")
AUTO_JOIN_CAP = int(os.environ.get("AUTO_JOIN_CAP", "15"))

# --- LLM --------------------------------------------------------------------
# claude-opus-4-8 is the default. For this workload (short, high-volume
# extract/classify) claude-haiku-4-5 is ~5x cheaper and plenty capable —
# set LLM_MODEL=claude-haiku-4-5 once you've confirmed quality on real posts.
LLM_MODEL = os.environ.get("LLM_MODEL", "claude-opus-4-8")
# The post text people actually read is worth a stronger model; extraction isn't.
# Defaults to LLM_MODEL if COMPOSE_MODEL isn't set.
COMPOSE_MODEL = os.environ.get("COMPOSE_MODEL", LLM_MODEL)
# ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN read by the SDK from the env automatically.

# --- Geocoding ----------------------------------------------------------------
# Yandex's Geocoder HTTP API — much better coverage of small Kaliningrad venues
# than free alternatives (OSM/Nominatim), which we measured at ~13% found with
# occasional wrong results. Free tier key from developer.tech.yandex.ru.
YANDEX_GEOCODER_KEY = os.environ.get("YANDEX_GEOCODER_KEY", "").strip()


def llm_gateways() -> list:
    """Ordered list of LLM gateways to try (primary + optional fallbacks).
    Fallbacks let a dead gateway not kill the pipeline. Extra ones go in env
    LLM_FALLBACKS as JSON: [{"base_url":..,"key":..,"auth":true,"model":..,
    "compose_model":..}, ...] (auth=true → Bearer, else x-api-key)."""
    gws = []
    key = (os.environ.get("ANTHROPIC_API_KEY", "").strip()
           or os.environ.get("ANTHROPIC_AUTH_TOKEN", "").strip())
    if key:
        gws.append({
            "base_url": os.environ.get("ANTHROPIC_BASE_URL", "").strip() or None,
            "key": key,
            "auth": bool(os.environ.get("ANTHROPIC_AUTH_TOKEN", "").strip())
                    and not os.environ.get("ANTHROPIC_API_KEY", "").strip(),
            "model": LLM_MODEL, "compose_model": COMPOSE_MODEL,
        })
    raw = os.environ.get("LLM_FALLBACKS", "").strip()
    if raw:
        try:
            for g in json.loads(raw):
                gws.append({
                    "base_url": g.get("base_url"), "key": g.get("key"),
                    "auth": bool(g.get("auth")),
                    "model": g.get("model", LLM_MODEL),
                    "compose_model": g.get("compose_model", g.get("model", COMPOSE_MODEL)),
                })
        except Exception as e:
            print(f"[config] bad LLM_FALLBACKS: {e}")
    return gws


LLM_GATEWAYS = llm_gateways()

# --- Sources ----------------------------------------------------------------
# List of chats/channels to watch, filled from your Telegram export.
# Each entry: a @username, a numeric id, or a t.me/joinchat link's resolved id.
# Kept in a separate JSON so you can edit sources without touching code.
SOURCES_FILE = BASE / "sources.json"


def load_sources() -> list:
    if SOURCES_FILE.exists():
        return [entry for entry in json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
                if not is_blocked_source(str(source_chat(entry)))]
    return []


# A source entry is normally a plain @handle or numeric chat id (whole chat).
# It MAY instead be {"chat": <handle-or-id>, "topic": <forum_topic_id>} to
# scope to a single topic of a multi-topic forum supergroup (e.g. one relevant
# thread — "Афиша мероприятий" — inside an otherwise irrelevant services chat
# with 30+ unrelated topics). These helpers unwrap either shape.
def source_chat(s):
    return s["chat"] if isinstance(s, dict) else s


def source_topic(s) -> int | None:
    return s.get("topic") if isinstance(s, dict) else None


def source_label(s) -> str:
    chat = str(source_chat(s))
    topic = source_topic(s)
    return f"{chat}#{topic}" if topic else chat


# --- Timing -----------------------------------------------------------------
# Only take events happening within this many days — a channel about "what's on
# soon" shouldn't queue things months out. Events dated further ahead are skipped.
HORIZON_DAYS = int(os.environ.get("HORIZON_DAYS", "14"))
# Minutes between an event being parsed and its automatic publication. During
# this window you can edit or skip it; do nothing and it posts itself.
MODERATION_WINDOW_MIN = int(os.environ.get("MODERATION_WINDOW_MIN", "120"))
# How often the scheduler checks for events due to post (seconds).
SCHEDULER_TICK_SEC = int(os.environ.get("SCHEDULER_TICK_SEC", "60"))
# How often the pinned "week ahead" board is rebuilt (minutes).
DIGEST_REFRESH_MIN = int(os.environ.get("DIGEST_REFRESH_MIN", "15"))
# How many days ahead the board covers.
DIGEST_DAYS = int(os.environ.get("DIGEST_DAYS", "7"))
# A finished event's channel post stays up through its own end day plus this
# many extra days, then gets deleted (cleanup_worker in moderator.py) —
# otherwise the channel/pinboard accumulates every event ever posted forever.
CLEANUP_GRACE_DAYS = int(os.environ.get("CLEANUP_GRACE_DAYS", "0"))
# Local hour the "today" board (daily_board_worker) is posted+pinned each
# morning. It's auto-unpinned once the day it covers is over — independent
# of WEEKLY_DIGEST_HOUR above, which is a once-a-week snapshot repost, not
# this always-current daily one.
DAILY_BOARD_HOUR = int(os.environ.get("DAILY_BOARD_HOUR", "8"))
# Local hour each evening the FULL next day's plan (including events whose own
# channel post hasn't gone out yet, as long as they're already composed) is
# sent to MOD_CHAT — lead time to hand-make a poster image for tomorrow's
# board before tomorrow even starts.
EVENING_PREVIEW_HOUR = int(os.environ.get("EVENING_PREVIEW_HOUR", "20"))

# How often the text-quality audit pass (qa_worker) re-checks freshly composed
# posts against their own source facts — catches the language-mixing/
# fabrication bugs that slip past compose()'s own inline checks (confirmed
# real incidents, not hypothetical). Each event is only ever checked once
# (qa_checked flag), so a shorter interval mainly means faster turnaround on
# already-posted mistakes, not repeated cost on the same events.
QA_INTERVAL_HOURS = int(os.environ.get("QA_INTERVAL_HOURS", "3"))
# How far back into already-posted events qa_worker still bothers looking —
# older posts have likely scrolled past where a fix would matter much.
QA_POSTED_LOOKBACK_HOURS = int(os.environ.get("QA_POSTED_LOOKBACK_HOURS", "48"))
# Off switch for qa_worker's LLM re-check pass (one verify() call per event in
# the lookback window, every QA_INTERVAL_HOURS) — a real token-spend lever,
# not just a formality, since it re-checks everything again on top of the
# normal normalize+compose cost. Turned off 2026-08-22 to conserve tokens
# after an outage; flip back to "1" once that's no longer a concern.
QA_ENABLED = os.environ.get("QA_ENABLED", "1") not in ("0", "false", "")
# Opt in to automatic first comments. Reader discussions remain independent.
SEED_COMMENT_ENABLED = os.environ.get("SEED_COMMENT_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")
# Off switch for composer's proofreading pass (one extra LLM call per post,
# on top of the main compose() call — roughly doubles per-post cost). Real
# tradeoff, unlike the two above: this pass is what caught missing
# prepositions, glued-together words, and invented-word bugs all session —
# turning it off trades some of that safety net for tokens. Turned off
# 2026-08-29 during a balance crunch; flip back to "1" once resolved.
PROOFREAD_ENABLED = os.environ.get("PROOFREAD_ENABLED", "1") not in ("0", "false", "")

# Never publish more often than this (minutes) — throttles auto-posting so the
# channel doesn't flood. Your manual "✅ Сейчас" ignores it.
POST_MIN_INTERVAL_MIN = int(os.environ.get("POST_MIN_INTERVAL_MIN", "30"))

# Sources that are never ingested: comma-separated, case-insensitive substrings
# matched against the source label (channel username or title). Checked in the
# reader before any LLM call and again in db.insert_pending as a backstop.
BLOCKED_SOURCES = [s.strip().lower() for s in os.environ.get(
    "BLOCKED_SOURCES", "калининградская лига тенниса,kaliningrad_tennis_league").split(",") if s.strip()]
BLOCKED_SOURCES.extend(("favorcenter", "favoryoga", "йога-дом фавор", "фавор йога",
                        "namaste39shahmatnaya", "намасте на шахматной"))


def is_blocked_source(label) -> bool:
    low = (label or "").lower()
    return any(b in low for b in BLOCKED_SOURCES)


# Routine classes that never get their own channel post (they stay on the day and
# week boards): case-insensitive regex over title/headline. Set SOLO_BAN_RE in .env
# to change it; an empty value disables the rule.
_SOLO_BAN = os.environ.get(
    "SOLO_BAN_RE",
    r"йог|хатха|айенгар|пилатес|стретчинг|растяжк|зумб|группов\w+\s+программ",
)
SOLO_BAN_RE = re.compile(_SOLO_BAN, re.IGNORECASE) if _SOLO_BAN.strip() else None


def is_solo_banned(ev: dict) -> bool:
    return bool(SOLO_BAN_RE and SOLO_BAN_RE.search(f"{ev.get('title') or ''} {ev.get('headline') or ''}"))


# Ranking (ranking.py): pick the best open candidate for each slot instead of the
# first due one. RANK_PULL=0 returns to the old planned-slot order. Candidates
# scoring below RANK_MIN (0..1) are not auto-posted; they stay on the afisha boards.
RANK_PULL = os.environ.get("RANK_PULL", "1") not in ("0", "false", "")
RANK_MIN = float(os.environ.get("RANK_MIN", "0.45"))

# Hard ceiling on auto-posts per local calendar day (0 = no ceiling). The
# 2026-08-29 strategy review (141 subscribers, view rate 4-8%) asked for 3-4 a
# day; the interval above alone still allows ~28 in the 09-23 window. Events
# starting within URGENT_WINDOW_HOURS bypass the ceiling, manual "Сейчас" and
# user-scheduled posts are not counted against it either.
DAILY_CAP = int(os.environ.get("DAILY_CAP", "4"))
# The "open the afisha on the map" mini-app button on the boards. Off: the mini-app
# needs a public HTTPS address (domain + reverse proxy) and the app URL in BotFather
# pointing at it; the API itself only listens on 127.0.0.1 now. Set MAP_ENABLED=1 once
# that exists.
MAP_ENABLED = os.environ.get("MAP_ENABLED", "0") in ("1", "true", "yes")
# Category hashtags (#Кёниг_…) under every post. Off by default: at this audience size
# nobody navigates by them and a wrongly guessed category makes them noise.
POST_HASHTAGS = os.environ.get("POST_HASHTAGS", "0") in ("1", "true", "yes")
# Automatically generate editorial covers (Nano Banana / OpenAI) for curated roundups
# and events that have no photo in the original post. Off by default until an image API is funded.
AUTO_COVERS = os.environ.get("AUTO_COVERS", "0") in ("1", "true", "yes")
# Weekly curated roundups: Friday top-5 for the weekend & Wednesday free events list.
WEEKEND_TOP_ENABLED = os.environ.get("WEEKEND_TOP_ENABLED", "1") not in ("0", "false", "")
FREE_ROUNDUP_ENABLED = os.environ.get("FREE_ROUNDUP_ENABLED", "1") not in ("0", "false", "")

# Don't announce an event earlier than this many days before it happens — a
# "what's on soon" channel shouldn't post a teaser two weeks out. The scheduler
# places each event in the window [start - LEAD_DAYS, start - MIN_LEAD_HOURS].
LEAD_DAYS = int(os.environ.get("LEAD_DAYS", "5"))
# ...and never LATER than this many hours before it starts — people need lead
# time to actually decide to go. Post lands at least this long before the event.
# Raised 3->4 2026-08-29 (real incident: an out-of-town show landed with only
# the old 3h gap, too tight once you factor in the drive).
MIN_LEAD_HOURS = int(os.environ.get("MIN_LEAD_HOURS", "4"))
# Extra hours added on top of MIN_LEAD_HOURS for an event outside Kaliningrad
# city itself (see scheduling._REGION_TOWNS) — reaching it takes actual travel
# time, not just a walk over, so it needs more notice to be decidable.
REGION_EXTRA_LEAD_HOURS = int(os.environ.get("REGION_EXTRA_LEAD_HOURS", "2"))

# Among posts that are already due, one whose own event starts within this
# many hours jumps ahead of older-but-not-time-critical backlog (a book club
# next week shouldn't hold up a dance meetup happening tonight). Posts outside
# this window still publish oldest-assigned-slot-first, so evergreen backlog
# isn't starved once nothing urgent is waiting.
URGENT_WINDOW_HOURS = int(os.environ.get("URGENT_WINDOW_HOURS", "24"))

# Quiet hours (Kaliningrad local, 24h): no auto-posting in [start, end).
# Events parsed at night wait until morning. Default 23:00–09:00.
QUIET_START_HOUR = int(os.environ.get("QUIET_START_HOUR", "23"))
QUIET_END_HOUR = int(os.environ.get("QUIET_END_HOUR", "9"))

# Weekly snapshot digest (with a push) — posted once a week as a fresh message,
# separate from the always-pinned live board. Monday=0 … Sunday=6.
WEEKLY_DIGEST_DOW = int(os.environ.get("WEEKLY_DIGEST_DOW", "0"))
WEEKLY_DIGEST_HOUR = int(os.environ.get("WEEKLY_DIGEST_HOUR", "9"))

DB_PATH = Path(os.environ["KLD_DB_PATH"]) if os.environ.get("KLD_DB_PATH") else BASE / "events.db"  # override: tests

# Downloaded photos from source posts (past-gathering shots) live here.
MEDIA_DIR = BASE / "media"

# Curated map: venue name -> its TG/Instagram links. See venues.json.example.
VENUES_FILE = BASE / "venues.json"
