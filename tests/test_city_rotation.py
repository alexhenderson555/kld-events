import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def sections(tmp_path, monkeypatch):
    import channel_features as cf
    monkeypatch.setattr(cf.db, "DB_PATH", tmp_path / "test.db")
    cf.db.init()
    monkeypatch.setattr(cf.config, "DAILY_CAP", 4)
    monkeypatch.setattr(cf.config, "PUBLISH_CHANNEL", "fake")
    monkeypatch.setattr(cf, "topic_rows", lambda *_: [])
    return cf


def tick(cf, bot, day=15, hour=11):
    local = datetime(2026, 12, day, hour, tzinfo=timezone.utc)
    asyncio.run(cf.maybe_topic(bot, local, local - cf.OFFSET))


def test_eight_weeks_across_year(sections, monkeypatch):
    cf = sections
    start = date(2026, 12, 14)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(id=9)))
    monkeypatch.setattr(cf, "topic_text", lambda k, rows: k)
    cities = []
    for offset in range(56):
        day = start + timedelta(days=offset)
        kind, hour = cf.plan(day)
        local = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=hour)
        monkeypatch.setattr(cf, "topic_rows", lambda *_: [{"id": offset * 10 + i} for i in range(3)])
        if kind in cf.SPECIAL:
            cf.db.set_meta(cf.SPECIAL[kind], day.strftime("%G-W%V"))
            local += timedelta(hours=3)
        before = bot.send_message.await_count
        for _ in range(2):
            asyncio.run(cf.maybe_topic(bot, local, local - cf.OFFSET))
        assert bot.send_message.await_count - before == int(kind not in cf.SPECIAL)
        if kind.startswith("city:"):
            cities.append(kind[5:])
            assert not cf.db.get_meta("topic:" + day.isoformat())
    assert sorted(cities) == sorted(cf.city_ideas.TOPICS)


def test_slot_limit_and_lock(sections, monkeypatch):
    cf = sections
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(id=4)))
    tick(cf, bot, hour=10)
    tick(cf, bot, hour=18)
    monkeypatch.setattr(cf, "plan", lambda day: ("city:date", 11))
    monkeypatch.setattr(cf.db, "count_posted_on_local_day", lambda *_: 4)
    tick(cf, bot)
    bot.send_message.assert_not_awaited()
    monkeypatch.setattr(cf.db, "count_posted_on_local_day", lambda *_: 0)
    tick(cf, bot)
    tick(cf, bot)
    bot.send_message.assert_awaited_once()
    assert cf.city_ideas.TOPICS["date"].title in bot.send_message.await_args.args[1]
    assert cf.db.get_meta("idea_sent:date") == "2026-12-15"
    tick(cf, bot, 16, 14)
    assert bot.send_message.await_count == 1
    tick(cf, bot, 16, 15)
    assert bot.send_message.await_count == 1


def test_uncertain_delivery(sections, monkeypatch):
    monkeypatch.setattr(sections, "plan", lambda day: ("city:date", 11))
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=TimeoutError))
    with pytest.raises(TimeoutError):
        tick(sections, bot)
    tick(sections, bot)
    bot.send_message.assert_awaited_once()


def test_pair_price(sections):
    cf = sections
    ev = dict(category="киноклуб", title="Кино", time="18:00", date="2026-12-19")
    for price, ok in [("500 ₽", True), ("501 ₽", False), ("от 300 ₽", False), ("донат", False), ("", False)]:
        assert cf.editorial.matches(dict(ev, price=price), "pair", date(2026,12,19)) == ok
    assert not cf.editorial.matches(dict(ev, price="400 ₽", reg_info="депозит"), "pair", date(2026,12,19))


def test_pair_fallback_stays_for_two(sections, monkeypatch):
    cf = sections
    monkeypatch.setattr(cf, "topic_rows", lambda kind, now: [] if kind in ("pair","date") else [{"id": i} for i in range(3)])
    assert cf.select_section("pair", datetime(2026, 12, 19, 8, tzinfo=timezone.utc))[0] == "city:date"

def test_no_game_or_unreviewed_fallback(sections, monkeypatch):
    cf = sections
    assert "game" not in cf.city_ideas.TOPICS
    assert all("city:game" not in week for week in cf.ROTATION)
    monkeypatch.setitem(cf.city_ideas.TOPICS, "game", cf.city_ideas.TOPICS["rain"])
    for key in cf.AUTO_CITY:
        cf.db.set_meta("idea_sent:" + key, "2026-12-14")
    assert cf.select_section("city:game", datetime(2026, 12, 15, 9, tzinfo=timezone.utc)) is None

def test_no_filler_or_reprinting(sections):
    cf = sections
    now = datetime(2026, 12, 19, 8, tzinfo=timezone.utc)
    assert cf.select_section("solo", now) is None
    cf.db.set_meta("idea_sent:date", "2025-01-01")
    assert cf.select_section("pair", now) is None
    assert cf.select_section("city:date", now) is None
    cf.db.set_meta("idea_last_day", "2026-12-18")
    assert cf.select_section("city:local", now) is None
