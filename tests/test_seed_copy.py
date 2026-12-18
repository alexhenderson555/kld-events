import asyncio
from unittest.mock import AsyncMock


def test_final_post_only(monkeypatch):
    import moderator, composer, render
    monkeypatch.setattr(moderator, "SEED_COMMENT_ENABLED", True)
    monkeypatch.setattr(moderator.db, "seed_recent", lambda: [])
    ev = dict(headline="«Легендарная Шляпа»", category="настолки",
              summary="Очумелые ручки", body="Слова показывают пантомимой.",
              date="2026-12-16", time="19:00", place="Сухомятка", price="350 ₽")
    post = render.fmt(ev, afisha_links=("https://example.com/secret", None))
    model = AsyncMock(return_value=composer.Seed(text="Кто хочет играть в Очумелые ручки?"))
    monkeypatch.setattr(composer, "parse_json", model)
    result = asyncio.run(moderator._seed_comment(post))
    prompt = model.await_args.args[1]
    assert "Легендарная Шляпа" in prompt and ev["body"] in prompt
    assert all(x not in prompt for x in ("Очумелые", "secret", "<b>"))
    assert result == "Кто ищет компанию за игровым столом?"


def test_seed_choices_and_outage(monkeypatch):
    import composer
    model = AsyncMock(side_effect=composer.LLMUnavailable())
    monkeypatch.setattr(composer, "parse_json", model)
    assert "игрок" in asyncio.run(composer.seed_comment("Квиз"))
    assert "фильм" in asyncio.run(composer.seed_comment("В киноклубе"))
    assert "игрок" not in asyncio.run(composer.seed_comment("Выставка"))
    choice = "Кто хочет пойти вместе?"
    model.side_effect = None
    model.return_value = composer.Seed(text=choice)
    assert asyncio.run(composer.seed_comment("Показ фильма")) == choice

def test_history_only_after_delivery(tmp_path, monkeypatch):
    import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "events.db")
    db.init()
    db.seed_add(9, "queued")
    assert not db.seed_recent()
    for i in range(16):
        db.seed_remember(i, str(i))
    db.seed_remember(15, "duplicate")
    assert db.seed_recent() == [str(i) for i in range(15, 0, -1)]


def test_context_repeat_and_skip(monkeypatch):
    import composer as c
    text = "🎲 Шляпа\nОбъяснение слов и пантомима."
    options = c.seed_options(text)
    assert any("без слов" in q for q in options)
    joke = c._LIGHT["пантомим"]
    assert joke in options
    assert joke not in c.seed_options(text, [c._LIGHT["караоке"]])
    assert options[0] not in c.seed_options(text, [options[0].upper().replace("?", "!")])
    model = AsyncMock(return_value=c.Seed(text="SKIP"))
    monkeypatch.setattr(c, "parse_json", model)
    for post in ("Предложение", "🎸 Концерт памяти", "Выставка отменена", "📌 Беседа\n📍 Киноклуб"):
        assert not asyncio.run(c.seed_comment(post))
    assert not asyncio.run(c.seed_comment(text, options))
    model.assert_not_awaited()
    assert not asyncio.run(c.seed_comment(text))
    model.assert_awaited_once()


def test_foreign_or_repeated_answer_cannot_pass(monkeypatch):
    import composer as c
    post = "🎬 Показ с субтитрами"
    valid = c.seed_options(post)
    assert any("субтитр" in q or "оригинале" in q for q in valid)
    for text in (valid[0], "Кому нужен игрок?", "Очумелые ручки", "Приходите в 16:00", "https://example.org"):
        monkeypatch.setattr(c, "parse_json", AsyncMock(return_value=c.Seed(text=text)))
        assert asyncio.run(c.seed_comment(post, [valid[0]])) in valid[1:]


def test_disabled_means_silence(monkeypatch):
    import composer, moderator
    monkeypatch.setattr(moderator, "SEED_COMMENT_ENABLED", False)
    generate = AsyncMock()
    monkeypatch.setattr(composer, "seed_comment", generate)
    assert asyncio.run(moderator._seed_comment("Киноклуб")) == ""
    generate.assert_not_awaited()
