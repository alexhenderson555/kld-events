"""
Verify every source is actually Kaliningrad-related (no LLM). Fetches each
public channel's t.me/s preview and looks for city markers in title/description/
recent posts. Flags channels with no marker for manual review. Run locally.
"""

import json
import re
import time
import urllib.request

# strong toponym markers only (NO bare "39" — it matches years/prices/counts)
MARKERS = re.compile(
    r"калинингр|кёниг|кениг|kenig|königsberg|кёнигсберг|kld|kgd|"
    r"куршск|зеленоградск|светлогорск|балтийск|янтарн|преголя|амалиенау|раушен|"
    r"черняховск|правдинск|светлогор",
    re.IGNORECASE,
)
UA = {"User-Agent": "Mozilla/5.0"}

sources = [s for s in json.load(open("sources.json", encoding="utf-8")) if s.startswith("@")]
kld, flag, err = [], [], []

for i, s in enumerate(sources, 1):
    h = s.lstrip("@")
    try:
        html = urllib.request.urlopen(
            urllib.request.Request(f"https://t.me/s/{h}", headers=UA), timeout=15
        ).read().decode("utf-8", "replace")
        # channel preview has posts; group/chat preview is just a join page (short)
        has_posts = "tgme_widget_message" in html
        # handle ending in 39 (KLD region code) is itself a weak KLD signal
        hit = bool(MARKERS.search(html)) or h.lower().endswith("39") or h.lower().endswith("kld") or h.lower().endswith("kgd")
        if hit:
            kld.append(s)
        elif not has_posts:
            flag.append(f"{s} (чат/нет превью — проверь вручную)")
        else:
            flag.append(f"{s} (посты есть, но маркеров города НЕТ)")
    except Exception as e:
        err.append(f"{s} ({type(e).__name__})")
    time.sleep(0.4)
    if i % 20 == 0:
        print(f"...{i}/{len(sources)}")

print(f"\n=== KLD-подтверждено: {len(kld)} ===")
print(f"=== ФЛАГ на проверку: {len(flag)} ===")
for x in flag:
    print("  ", x)
print(f"=== ошибки загрузки: {len(err)} ===")
for x in err:
    print("  ", x)
json.dump({"kld": kld, "flag": flag, "err": err},
          open("city_check_result.json", "w", encoding="utf-8"), ensure_ascii=False, indent=2)
