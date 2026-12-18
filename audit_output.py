"""Check what readers actually get: render real posts, the day board and the week board
from the live DB and look for leftovers (map buttons, hashtags, the mini-app link).
Read-only, sends nothing.    .venv/bin/python audit_output.py"""
import re
from datetime import date, timedelta

import config
import db
import render

BAD = {"карте": "кнопка/ссылка «на карте»", "startapp": "ссылка мини-приложения", "#Кёниг": "хэштег",
       "Открыть афишу": "кнопка карты на афише", "Выбор недели": "заголовок выбора недели (ок только в четверг)"}

rows = db.full_plan_for_date((date.today() + timedelta(days=1)).isoformat())[:6]
texts = {f"пост #{r['id']}": render.fmt(r) for r in rows}
texts["афиша дня"] = render.daily_board_text(rows)
texts["афиша недели"] = render.digest_text()
for name, t in texts.items():
    hits = [msg for key, msg in BAD.items() if key in t]
    links = len(re.findall(r"<a href", t))
    print(f"{name:14} ссылок {links:>3}  утечки: {', '.join(hits) or 'нет'}")
print("MAP_ENABLED =", config.MAP_ENABLED, "| POST_HASHTAGS =", config.POST_HASHTAGS)
