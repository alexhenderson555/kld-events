"""Evergreen editorial previews. No channel client, scheduler or event writes."""
import asyncio
from dataclasses import dataclass
from html import escape
import re

from pydantic import BaseModel, Field


@dataclass(frozen=True)
class Collection:
    title: str
    intro: str
    examples: tuple[str, ...]
    cards: tuple[tuple[str, str, str], ...]


VISIT = "https://visit-kaliningrad.ru/entertainment/sights/"

TOPICS = {
    "date": Collection(
        "Свидание у маяка · куда идти дальше",
        "У нас два варианта для первого свидания. Короткий — до Юбилейного моста. Если разговор пошёл, возвращаемся вдоль воды и идём на остров Канта.",
        ("На первое свидание мы бы выбрали маршрут, который легко продлить прямо на ходу.",),
        (
            ("Старт · Рыбная деревня",
             "Место встречи — у маяка со стороны набережной. Если кто-то из вас пришёл раньше, компанию составит бронзовый кот в пенсне. Он сидит на фонаре маяка.",
             VISIT + "sightseeings/rybnaya-derevnya/"),
            ("Вид на Рыбную деревню",
             "От маяка идите вдоль воды до Юбилейного моста. На середине моста хорошо видно, как цветные фасады выстроились вдоль берега.",
             VISIT + "bridges/yubilejnyj-most/"),
            ("Если хочется ещё погулять",
             "Возвращайтесь мимо маяка к Медовому мосту. Он ведёт на остров Канта. За собором можно продолжить прогулку по парку скульптуры.",
             "https://www.klgd.ru/city/tourism/sights_k/parks/detail.php?ID=101134&print=Y"),
        )),
    "rain": Collection(
        "Где в Калининграде погулять под крышей",
        "Во Фридландских воротах даже брусчатка настоящая. По ней когда-то ехали через ворота, а теперь вдоль мостовой стоят витрины старого города.",
        ("Если дождь застал на острове, в башне собора можно остаться ещё на четыре этажа.",),
        (
            ("Фридландские ворота · Дзержинского, 30",
             "В экспозиции «Дорога в гороД» есть почта, фотоателье и кинотеатр. С почты можно отправить настоящую открытку.",
             "https://fvmuseum.ru/"),
            ("Музей Канта · остров Канта",
             "В башне собора мы бы задержались на втором этаже. Там воссоздали Валленродтскую библиотеку, а в соседнем зале собрали городские печати и старые деньги.",
             "https://sobor39.ru/about/museum/"),
            ("Музей янтаря · площадь Маршала Василевского, 1",
             "Здесь нас больше всего интересуют крошечные насекомые и кусочки растений. Миллионы лет назад они увязли в смоле и так и остались внутри янтаря.",
             "https://ambermuseum.ru/about_museum/about_museum/"),
        )),
    "history": Collection(
        "В Королевских воротах замуровали книгу",
        "В 2005 году, к юбилею Калининграда, в стену заложили стеклянный футляр. Внутри — книга «Город моей мечты» о том, каким тогда представляли Калининград будущего.",
        ("У этих ворот есть две истории. Одну видно с улицы, вторую замуровали в стене.",),
        (
            ("Королевские ворота · Фрунзе, 112",
             "У ворот есть ещё одна любопытная деталь. Название на 39 лет старше самого здания. Королевскими ворота стали в 1811 году, а те, что стоят на Фрунзе сейчас, достроили в 1850-м.",
             VISIT + "gates/korolevskie-vorota/"),

        )),
    "local": Collection(
        "От морского дна до орбиты за одну прогулку",
        "На набережной Петра Великого стоят два судна с удивительно разными биографиями. Одно побывало у Марианской впадины. Другое успело сменить профессию и попасть в космическую программу.",
        ("На одной набережной можно увидеть два корабля и пройти путь от дна океана до орбиты.",),
        (
            ("«Космонавт Виктор Пацаев»",
             "В 1968 году его построили как лесовоз «Семён Косинов». Через десять лет переоборудовали в судно космической связи, а в 1979-м оно вышло в первый «космический» рейс.",
             "https://visit-kaliningrad.ru/entertainment/culture/museums/nauchno-issledovatelskoe-sudno-kosmonavt-viktor-patsaev/"),
            ("«Витязь»",
             "Именно с борта «Витязя» учёные измерили глубину Марианской впадины. За 65 научных рейсов он прошёл около 800 тысяч миль.",
             "https://world-ocean.ru/vityaz"),
            ("Где посмотреть",
             "Набережная исторического флота у Музея Мирового океана, набережная Петра Великого, 1. Оба судна видно с берега.",
             "https://www.culture.ru/institutes/21131/naberezhnaya-istoricheskogo-flota"),
        )),
    "escape": Collection(
        "Светлогорск на полдня · от вокзала к озеру Тихому",
        "Ветер с моря — хороший повод выйти из электрички на станцию раньше. У Светлогорска-1 начинается прогулка через лес к озеру, а дальше можно подняться к глиняному Кёнигсбергу.",
        ("У поездки в Светлогорск есть хороший запасной план на случай ветра с моря.",),
        (
            ("Светлогорск-1 → озеро Тихое",
             "Выбирайте поезд с остановкой на Светлогорске-1. От вокзала идите через лес к бывшему Мельничному пруду. Так раньше называли озеро, с берегов которого начинался курорт Раушен.",
             VISIT + "sightseeings/ozero-tikhoe/"),
            ("Южный берег → парк «Муза»",
             "Если хочется короткой прогулки, оставайтесь у воды. На южном берегу проложены пешеходные дорожки, есть амфитеатр и полуротонда с художницей за мольбертом.",
             VISIT + "skvery-i-parki/park-tvorchestva-muza/"),
            ("Если есть время на подъём в город",
             "Идите к переулку Сказочника Гофмана. Под соснами там стоит глиняный макет Кёнигсберга 1520 года. Весь город уместился на площадке 9 × 12 метров.",
             "https://visit-kaliningrad.ru/blog/svetlogorsk/"),
        )),
}


class Lead(BaseModel):
    headline: str = Field(min_length=8, max_length=85)
    body: str = Field(min_length=25, max_length=220)


SYSTEM = """Ты редактор городского канала Калининграда. Напиши только заголовок и короткое вступление
к готовому материалу. Сохрани тему и порядок маршрута.
Скажи, куда идти и что там посмотреть. Никаких игр, загадок и заданий читателю. Избегай общих фраз вроде «небанальные сценарии», «провести время с пользой», «новые смыслы». Разговорный русский. Обращайся на вы. Без новых фактов, названий мест, дат, обещаний, цен и ссылок.
Верни ровно две строки обычным текстом без разметки. Первая — заголовок до семи слов, вторая — одно короткое предложение до ста знаков. Карточки уже написаны. Примеры показывают тон, не повторяй их. Не упоминай редакцию или задание."""


def acceptable(lead, topic):
    if not lead:
        return False
    text = (lead.headline + " " + lead.body).casefold()
    if re.search(r"[\d<>@#₽*/\n]|https?|t\.me|[a-z]|[^\W\d_]*бесплат|вход|открыт|завтра|сегодня|билет|ежеднев|гарант|расписан|[一-鿿]", text):
        return False
    if re.search(r"небанальн|с пользой|новых смысл|игра с воображением|скрытые жемчужины|идеальн", text):
        return False

    def phrases(value):
        words = re.findall(r"\w+", value.casefold())
        return set(zip(words, words[1:], words[2:], words[3:], words[4:]))
    return not any(phrases(text) & phrases(sample) for sample in topic.examples)


async def generate_lead(system, prompt, topic):
    # A rejected draft must never put the channel's regular writers on cooldown.
    from llm import _CLIENTS
    writers = _CLIENTS[:1]
    writers += [(c, g) for c, g in _CLIENTS[1:] if "opus" in g["compose_model"].lower()][:1]
    for client, gateway in writers:
        try:
            result = await client.with_options(timeout=11, max_retries=0).messages.create(
                model=gateway["compose_model"], max_tokens=550, system=system,
                messages=[{"role": "user", "content": prompt}])
            if result.stop_reason != "end_turn":
                continue
            text = "".join(part.text for part in result.content if part.type == "text")
            lines = [line.strip(" *#") for line in text.splitlines() if line.strip()]
            if len(lines) == 2 and not any(re.match(r"^(заголовок|вступление|подводка)[: ]", line, re.I) for line in lines):
                candidate = Lead(headline=lines[0], body=lines[1])
                if acceptable(candidate, topic):
                    return candidate
        except Exception as exc:
            print("[city_ideas]", type(exc).__name__)
    return None


async def preview(key, generate=None):
    topic = TOPICS[key]
    prompt = "Тема — " + topic.title + "\n" + "\n".join(
        name + ". " + idea for name, idea, _ in topic.cards
    ) + "\nПримеры тона\n" + "\n".join(topic.examples)
    try:
        lead = await asyncio.wait_for((generate or generate_lead)(SYSTEM, prompt, topic), timeout=25)
    except Exception as exc:
        print("[city_ideas]", type(exc).__name__)
        lead = None
    generated = acceptable(lead, topic)
    title, intro = (lead.headline, lead.body) if generated else (topic.title, topic.intro)
    return format_collection(key, title, intro), generated


def format_collection(key, title=None, intro=None):
    topic = TOPICS[key]
    parts = ["<b>" + escape(title or topic.title) + "</b>", escape(intro or topic.intro)]
    for name, idea, url in topic.cards:
        heading = f'<a href="{escape(url)}">{escape(name)}</a>' if url else escape(name)
        parts.append(f"<b>{heading}</b>\n{escape(idea)}")
    if key == "rain":
        parts.append("Перед выходом проверьте часы работы и билеты на сайтах площадок.")
    return "\n\n".join(parts)


async def respond(event, admin, lock, generate=None):
    if not admin or not event.is_private or event.sender_id != admin:
        return
    args = event.raw_text.split()
    if len(args) != 2 or args[1] not in TOPICS:
        await event.respond("Черновики без публикации\n\n/ideas date — прогулки вдвоём\n"
                            "/ideas rain — если дождь\n"
                            "/ideas history — история города\n/ideas local — для своих\n/ideas escape — на полдня")
        return
    if lock.locked():
        await event.respond("Готовлю предыдущую подборку.")
        return
    async with lock:
        body, generated = await preview(args[1], generate)
        label = "вступление ИИ" if generated else "готовый текст без ИИ"
        await event.respond(f"<i>Черновик · {label}</i>\n\n" + body,
                            parse_mode="html", link_preview=False)
