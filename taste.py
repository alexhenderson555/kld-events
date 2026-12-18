"""
Taste model: learns from your approve/reject history (db.decisions) and scores a
new event 0..1 by how likely YOU are to want it — per source and per category,
with Bayesian smoothing so a cold start is neutral and grands are down-weighted.

Used to (a) show a relevance hint on the card and (b) drive autopilot: high-score
complete niche events auto-publish; doubtful ones wait for your ✅.
"""

import db


def _rate(pair, prior: float, strength: float = 4.0) -> float:
    """Smoothed approval rate: pulls toward `prior` until enough data.
    db.decision_stats() stores pairs as [rejects, approves] (index 0 = label 0, index 1 = label 1)."""
    r, a = pair
    return (a + prior * strength) / (a + r + strength)


def taste_score(source: str | None, category: str | None, is_grand=False) -> float:
    st = db.decision_stats()
    total = sum(st["overall"])
    overall = _rate(st["overall"], 0.5) if total else 0.5
    s = _rate(st["source"].get(source, [0, 0]), overall)
    ct = _rate(st["category"].get(category, [0, 0]), overall)
    score = 0.5 * s + 0.5 * ct
    if is_grand:
        score *= 0.4               # grands are off-brand — push down hard
    return max(0.0, min(1.0, score))


def label(score: float) -> str:
    return "высокая" if score >= 0.66 else "низкая" if score < 0.4 else "средняя"


def enough_data() -> bool:
    """True once there are enough decisions to trust the score (else neutral)."""
    return sum(db.decision_stats()["overall"]) >= 15
