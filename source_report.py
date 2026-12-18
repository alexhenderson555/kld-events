"""Read-only report: which sources earn their place. Run on the server:
    .venv/bin/python source_report.py [days]
Per source: events, share rejected / duplicate (same title+date seen from another
row) / missing place, and a score; then sources.json entries that produced nothing."""
import sqlite3
import sys
from collections import Counter, defaultdict

import config

days = int(sys.argv[1]) if len(sys.argv) > 1 else 30
c = sqlite3.connect(config.DB_PATH)
c.row_factory = sqlite3.Row
rows = c.execute(
    "SELECT source, status, title, date, place FROM events "
    "WHERE created_at >= datetime('now', ?)", (f"-{days} days",)).fetchall() \
    if "created_at" in [r[1] for r in c.execute("PRAGMA table_info(events)")] \
    else c.execute("SELECT source, status, title, date, place FROM events").fetchall()

seen = Counter((r["title"] or "").lower().strip() + "|" + (r["date"] or "") for r in rows)
by = defaultdict(list)
for r in rows:
    by[(r["source"] or "").lstrip("@")].append(r)

report = []
for s, rs in by.items():
    n = len(rs)
    rej = sum(1 for r in rs if r["status"] == "rejected") / n
    dup = sum(1 for r in rs if seen[(r["title"] or "").lower().strip() + "|" + (r["date"] or "")] > 1) / n
    noplace = sum(1 for r in rs if not r["place"]) / n
    good = sum(1 for r in rs if r["status"] in ("posted", "scheduled", "pending")) / n
    score = good - rej - dup - 0.5 * noplace
    report.append((score, s, n, rej, dup, noplace))

print(f"{'source':34} {'n':>4} {'rej':>5} {'dup':>5} {'noplace':>7} {'score':>6}")
for score, s, n, rej, dup, noplace in sorted(report):
    flag = "  <- кандидат на бан" if n >= 5 and score < 0.2 else ""
    print(f"{s[:34]:34} {n:>4} {rej:>5.0%} {dup:>5.0%} {noplace:>7.0%} {score:>6.2f}{flag}")

have = {s.lower() for s in by}
silent = []
for s in config.load_sources():
    label = (s if isinstance(s, str) else str(s.get("chat", s))).lstrip("@").lower()
    if label and label not in have and not label.startswith("http") and not label.lstrip("-").isdigit():
        silent.append(label)
print(f"\nИсточники без единого события ({len(silent)}): " + ", ".join(sorted(silent)[:80]))
