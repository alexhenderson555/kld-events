"""
The ASSISTANT: run the channel by talking to the bot in plain Russian. A free
message in the mod chat is sent here; the LLM either maps it to a concrete
action, PROPOSES a posting schedule with reasoning, or just answers as a helpful
operator. moderator.py owns execution + confirmation, so a misread never acts.

Deliberately thin: this only PARSES/REASONS (pure, no side effects).
"""

from datetime import datetime, timedelta, timezone
from typing import List, Optional

from pydantic import BaseModel

import db
import llm
from config import TZ_OFFSET_HOURS, QUIET_START_HOUR, QUIET_END_HOUR

KLD = timedelta(hours=TZ_OFFSET_HOURS)


class SlotProposal(BaseModel):
    event_id: int
    when: str               # time phrase, e.g. "8 июля 18:00"
    reason: str = ""        # why this slot (short)


class Intent(BaseModel):
    action: str
    event_id: Optional[int] = None
    event_id_2: Optional[int] = None
    when: Optional[str] = None
    headline: Optional[str] = None
    body: Optional[str] = None
    fields: Optional[dict] = None
    query: Optional[str] = None
    text: Optional[str] = None
    url: Optional[str] = None
    schedule: Optional[List[SlotProposal]] = None  # for recommend_schedule
    reply: Optional[str] = None                     # for advise / free answer
    summary: Optional[str] = ""


ACTIONS = {
    "schedule", "publish", "unpost", "reject",
    "edit_headline", "edit_body", "preview",
    "show_pending", "show_posted", "show_scheduled",
    "recommend_schedule",
    "advise",
    "none",
    "search_events", "create_event", "fetch_link", "edit_event", "swap_events", "manage_event", "chat"
}


def _now_kld() -> datetime:
    return datetime.now(timezone.utc) + KLD


def _catalog() -> str:
    lines = []
    for ev in db.list_active(120):
        post = ev.get("posted_at") if ev["status"] == "posted" else (
            ev.get("post_at") if ev["status"] == "scheduled" else None
        )
        when_post = "—"
        if post:
            try:
                when_post = (datetime.fromisoformat(post).astimezone(timezone.utc)
                             + KLD).strftime("%d.%m %H:%M")
            except Exception:
                when_post = post
        title = ev.get("headline") or ev.get("title") or "—"
        lines.append(
            f"#{ev['id']} [{ev['status']}] [{ev.get('category') or '?'}] событие {ev.get('date') or '?'} "
            f"{ev.get('time') or ''} | время поста (факт или ручное назначение): {when_post} | {title}")
    return "\n".join(lines) if lines else "(каталог пуст)"


SYSTEM = """Ты — умный ИИ-ассистент Telegram-канала о событиях Калининграда (@niche_kld).
Твоя задача — понимать любые запросы владельца и переводить их в конкретные действия (intents), либо отвечать текстом.
Ты должен работать безотказно и понимать человеческую речь.

Сейчас по Калининграду: {now}. Тихие часы: с {qs}:00 до {qe}:00.

Верни ОДНО поле action из списка:
- search_events — найти события по смыслу/словам. Заполни поле query текстом запроса.
- create_event — создать новое событие из текста. Весь сырой текст/афишу положи в text.
- fetch_link — достать событие по ссылке. Ссылку положи в url.
- edit_event — изменить любые поля события (event_id). В fields положи словарь изменений, например {{"time": "20:00", "place": "Бахрома"}}. Поддерживаются: date, time, place, price, title. Если просят поменять фото, просто используй edit_event (загрузку фото код сделает сам). Если просят перенести выход поста, используй fields: {{"post_at": "завтра 18:00"}}.
- swap_events — поменять местами время выхода двух постов. Передай event_id и event_id_2.
- manage_event — вернуть пост в очередь (status="pending") или удалить насовсем (status="deleted"). Передай event_id и в fields: {{"status": "..."}}.
- chat — свободный диалог, вопрос или болтовня (ответ положи в reply).
- schedule — задать время автопубликации. Нужны event_id и when.
- publish — опубликовать сейчас (event_id).
- unpost — снять опубликованное (event_id).
- reject — забраковать (event_id).
- edit_headline / edit_body — заменить заголовок/описание (event_id + headline/body).
- preview — показать превью поста (event_id).
- show_scheduled / show_pending / show_posted — показать расписание/очередь/опубликованные.
- recommend_schedule — составить расписание для нескольких постов (заполни массив schedule: {{event_id, when, reason}}).
- advise — дать совет по контенту (ответ в reply).

Правила:
- summary — короткое подтверждение действия на русском для пользователя. Для chat summary оставь пустым, а ответ пиши в reply.
- Отвечай валидным JSON. Используй кавычки-ёлочки «» внутри строк вместо двойных.
- ВАЖНО ПРО РАСПИСАНИЕ: никогда не планируй выход поста на дату/время позже самого события! Пост должен выходить строго ДО начала события.
- ДЛЯ recommend_schedule ОБЯЗАТЕЛЬНО СОБЛЮДАЙ (это реальные лимиты канала, их однажды уже нарушили вручную):
  1. Лимит по темам — не больше 2 постов В ОДИН ДЕНЬ ВЫХОДА (не дня события, а именно даты публикации!) по каждой из тем: йога, падел, эхомару (Echomaru). Смотри на текст заголовка/названия каждого поста в каталоге, а не только на категорию — например «Падел для новичков» и «Тренировка по паделу» — это тема «падел», даже если названы по-разному.
  2. Не ставь два поста ОДНОЙ категории (см. [категория] в каталоге) на соседние по времени слоты подряд без поста другой категории между ними — разбавляй порядок категорий.
  3. Предпочитай круглые слоты :00 и :30 (не :15/:45), если день не переполнен.

Каталог (id, статус, дата, время выхода, заголовок):
{catalog}"""


async def understand(text: str) -> Optional[Intent]:
    system = (SYSTEM
              .replace("{now}", _now_kld().strftime("%d.%m %H:%M, %A"))
              .replace("{qs}", str(QUIET_START_HOUR))
              .replace("{qe}", str(QUIET_END_HOUR))
              .replace("{catalog}", _catalog()))
    try:
        intent = await llm.parse_json(system, text, Intent, max_tokens=1024)
    except llm.LLMUnavailable:
        return None
    if not intent or intent.action not in ACTIONS:
        return None
    return intent
