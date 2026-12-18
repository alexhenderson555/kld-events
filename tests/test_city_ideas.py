import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telethon.extensions import html
from city_ideas import Lead, TOPICS, acceptable, preview, respond


def test_cards_immutable():
    for key, topic in TOPICS.items():
        generate = AsyncMock(return_value=Lead(
            headline="Куда пойти вдвоём", body="Выберите место, где ещё не бывали вместе."))
        text, ok = asyncio.run(preview(key, generate))
        assert ok and len(text) < 1800
        visible, entities = html.parse(text)
        links = [getattr(e, "url", None) for e in entities]
        for name, idea, url in topic.cards:
            assert name in visible and idea in visible and url in links
            assert not url or url.startswith("https://")
        assert "https://" not in generate.call_args.args[1]


def test_no_ai_and_invalid_replies():
    async def broken(*args, **kwargs):
        raise TimeoutError()
    topic = TOPICS["rain"]
    for generator in (broken, AsyncMock(return_value=None), AsyncMock(return_value=Lead(
            headline="Сегодня бесплатно", body="Все билеты можно взять за 0 ₽ по ссылке."))):
        text, ok = asyncio.run(preview("rain", generator))
        assert not ok and topic.title in text and "бесплатно" not in text
    for sample in [*topic.examples, "Зайдите сюда https://example.org", "<a>Подробности и расписание</a>"]:
        assert not acceptable(Lead(headline="Прогулка вдвоём", body=sample), topic)


def test_only_private_admin_and_no_background_sends():
    generate = AsyncMock(return_value=None)
    lock = asyncio.Lock()
    event = SimpleNamespace(sender_id=2, is_private=True, raw_text="/ideas date", respond=AsyncMock())
    asyncio.run(respond(event, 1, lock, generate))
    event.sender_id, event.is_private = 1, False
    asyncio.run(respond(event, 1, lock, generate))
    event.respond.assert_not_awaited()
    event.is_private = True
    event.raw_text = "/ideas"
    asyncio.run(respond(event, 1, lock, generate))
    assert "/ideas rain" in event.respond.await_args.args[0]
    generate.assert_not_awaited()
    event.raw_text = "/ideas date"
    asyncio.run(respond(event, 1, lock, generate))
    generate.assert_awaited_once()
    assert "Черновик" in event.respond.await_args.args[0]
    assert event.respond.await_args.kwargs["link_preview"] is False

def test_invalid_draft_uses_secondary_without_cooling_down_channel(monkeypatch):
    import llm
    def client(text):
        part = SimpleNamespace(type="text", text=text)
        call = AsyncMock(return_value=SimpleNamespace(stop_reason="end_turn", content=[part]))
        return SimpleNamespace(with_options=lambda **kw: SimpleNamespace(messages=SimpleNamespace(create=call)))
    clients = [
        (client("Бесплатная прогулка\nЗавтра вход свободный для всех."), {"compose_model":"sonnet"}),
        (client("Идеи для прогулки\nКакой уголок города вы узнаете по одной фотографии?"), {"compose_model":"opus"}),
    ]
    monkeypatch.setattr(llm, "_CLIENTS", clients)
    before = llm._EDITORIAL_RETRY_AT.copy()
    text, ok = asyncio.run(preview("date"))
    assert ok and "Какой уголок" in text
    assert before == llm._EDITORIAL_RETRY_AT
