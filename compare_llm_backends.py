"""One-off comparison: production Claude/Anthropic-gateway path vs
experimental Gemini path (llm.parse_json_gemini) on the same real posts —
both extraction accuracy (normalizer.Event) and copy style (composer.Post).

Not part of the app's own pipeline; run manually:

    python compare_llm_backends.py [N]   # N = how many recent posts (default 8)

Requires GEMINI_API_KEY in the environment (same .env the app loads).
"""

import asyncio
import sys
from datetime import date

import db
import normalizer
import composer
import llm
from llm import parse_json, LLMUnavailable

GEMINI_PACING_SEC = 10.0  # free-tier rate limit headroom between Gemini calls


async def _gemini_raw(system: str, user: str, model_cls, max_tokens: int, compose: bool) -> tuple:
    """Like llm.parse_json_gemini, but also returns the raw response text
    and the specific validation-step reason for a failure — parse_json_gemini
    only returns None either way, which isn't enough to tell "model said
    not-an-event" apart from "model's JSON didn't validate" apart from
    "gateway returned nothing" while debugging a new backend."""
    import os
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None, "", "no GEMINI_API_KEY"
    sys_full = f"{system}\n\n{llm._schema_hint(model_cls)}"
    model = llm._gemini_model(compose)
    try:
        text = await llm._gemini_call(sys_full, user, model, max_tokens, api_key)
    except Exception as e:
        return None, "", f"call failed: {e}"
    obj = llm._extract_obj(text)
    if obj is None:
        return None, text, "no JSON object in reply"
    if not llm._looks_like_real_reply(obj, model_cls):
        return None, text, "reply shares no fields with schema"
    try:
        return model_cls.model_validate(obj), text, None
    except Exception as e:
        return None, text, f"schema validation failed: {e}"


def _recent_raw_texts(n: int) -> list[tuple[str, str]]:
    """(raw_text, source) for the N most recent posted events with real text."""
    with db.closing(db._conn()) as c:
        rows = c.execute(
            """SELECT raw_text, source FROM events
               WHERE status = 'posted' AND raw_text IS NOT NULL
                 AND length(raw_text) > 40
               ORDER BY created_at DESC LIMIT ?""",
            (n,),
        ).fetchall()
        return [(r["raw_text"], r["source"]) for r in rows]


async def _extract_claude(raw_text: str, source: str) -> dict:
    sys_prompt = normalizer.SYSTEM + normalizer._get_venues_prompt()
    user = normalizer._context(raw_text, source, date.today(), "")
    try:
        ev = await parse_json(sys_prompt, user, normalizer.Event, max_tokens=1024)
    except LLMUnavailable as e:
        return {"error": f"extraction unavailable: {e}"}
    if ev is None or not ev.is_event or not (ev.title or ev.summary):
        return {"error": "no valid extraction / not-an-event"}
    return normalizer._to_dict(ev, source, raw_text)


async def _compose_claude(ev_dict: dict, raw_text: str) -> dict:
    facts = (
        f"Категория: {ev_dict.get('category')}\n"
        f"Название (черновое): {ev_dict.get('title')}\n"
        f"Место: {ev_dict.get('place') or '—'}\n"
        f"Суть: {ev_dict.get('summary') or ev_dict.get('title')}\n\n"
        f"Исходный пост:\n{raw_text[:1500]}"
    )
    try:
        post = await parse_json(composer.SYSTEM, facts, composer.Post, max_tokens=512, compose=True)
    except LLMUnavailable as e:
        return {"error": f"compose unavailable: {e}"}
    if post is None or not post.headline or not post.body:
        return {"error": "no valid composition"}
    return {"headline": post.headline, "body": post.body}


async def _extract_gemini(raw_text: str, source: str) -> dict:
    sys_prompt = normalizer.SYSTEM + normalizer._get_venues_prompt()
    user = normalizer._context(raw_text, source, date.today(), "")
    ev, raw_reply, reason = await _gemini_raw(sys_prompt, user, normalizer.Event, 1024, False)
    if ev is None:
        return {"error": reason or "unknown", "raw_reply": raw_reply[:400]}
    if not ev.is_event or not (ev.title or ev.summary):
        return {"error": f"model said not-an-event (is_event={ev.is_event})", "raw_reply": raw_reply[:400]}
    return normalizer._to_dict(ev, source, raw_text)


async def _compose_gemini(ev_dict: dict, raw_text: str) -> dict:
    facts = (
        f"Категория: {ev_dict.get('category')}\n"
        f"Название (черновое): {ev_dict.get('title')}\n"
        f"Место: {ev_dict.get('place') or '—'}\n"
        f"Суть: {ev_dict.get('summary') or ev_dict.get('title')}\n\n"
        f"Исходный пост:\n{raw_text[:1500]}"
    )
    post, raw_reply, reason = await _gemini_raw(composer.SYSTEM, facts, composer.Post, 512, True)
    if post is None or not post.headline or not post.body:
        return {"error": reason or "no valid composition", "raw_reply": raw_reply[:400]}
    return {"headline": post.headline, "body": post.body}


async def run_one(raw_text: str, source: str, idx: int) -> str:
    lines = [f"{'=' * 70}", f"[{idx}] source={source}", f"RAW: {raw_text[:300]!r}", "-" * 70]

    ev_dict = await _extract_claude(raw_text, source)
    if "error" in ev_dict:
        lines.append(f"CLAUDE extraction: {ev_dict['error']}")
    else:
        lines.append(
            f"CLAUDE extract: title={ev_dict.get('title')!r} "
            f"category={ev_dict.get('category')!r} date={ev_dict.get('date')} "
            f"time={ev_dict.get('time')} place={ev_dict.get('place')!r} "
            f"price={ev_dict.get('price')!r}"
        )
        post = await _compose_claude(ev_dict, raw_text)
        if "error" in post:
            lines.append(f"CLAUDE compose: {post['error']}")
        else:
            lines.append(f"CLAUDE headline: {post['headline']!r}")
            lines.append(f"CLAUDE body: {post['body']!r}")

    await asyncio.sleep(GEMINI_PACING_SEC)
    ev_dict_g = await _extract_gemini(raw_text, source)
    if "error" in ev_dict_g:
        lines.append(f"GEMINI extraction: {ev_dict_g['error']}")
        if ev_dict_g.get("raw_reply"):
            lines.append(f"GEMINI raw reply: {ev_dict_g['raw_reply']!r}")
    else:
        lines.append(
            f"GEMINI extract: title={ev_dict_g.get('title')!r} "
            f"category={ev_dict_g.get('category')!r} date={ev_dict_g.get('date')} "
            f"time={ev_dict_g.get('time')} place={ev_dict_g.get('place')!r} "
            f"price={ev_dict_g.get('price')!r}"
        )
        await asyncio.sleep(GEMINI_PACING_SEC)
        post_g = await _compose_gemini(ev_dict_g, raw_text)
        if "error" in post_g:
            lines.append(f"GEMINI compose: {post_g['error']}")
            if post_g.get("raw_reply"):
                lines.append(f"GEMINI raw reply: {post_g['raw_reply']!r}")
        else:
            lines.append(f"GEMINI headline: {post_g['headline']!r}")
            lines.append(f"GEMINI body: {post_g['body']!r}")
    return "\n".join(lines)


async def main(n: int) -> None:
    samples = _recent_raw_texts(n)
    print(f"Comparing {len(samples)} real recent posts (Claude vs Gemini)...\n")
    for i, (raw_text, source) in enumerate(samples, 1):
        report = await run_one(raw_text, source, i)
        print(report)
        print()


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 8
    asyncio.run(main(n))
