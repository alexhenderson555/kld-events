"""
LLM JSON helper that works on the real Anthropic API and on OpenAI-style proxies
that DON'T support native structured output (messages.parse). We ask for plain
JSON via messages.create, strip ```json``` fences, and validate ourselves.

Resilience: tries a chain of gateways (config.LLM_GATEWAYS = primary + fallbacks).
If ALL are unreachable it raises LLMUnavailable so callers can dead-letter the
input instead of silently dropping an event during an outage. If a gateway
responds but the content can't be parsed, returns None (not an outage).
"""

import asyncio
import json
import os
import re
from datetime import datetime, timezone
from typing import Type, TypeVar
from urllib.parse import urlparse

import httpx
from anthropic import AsyncAnthropic
from pydantic import BaseModel

import db
from config import LLM_GATEWAYS

T = TypeVar("T", bound=BaseModel)

_OUTAGE_META_KEY = "llm_outage_since"


def _redact(msg: str) -> str:
    """httpx errors embed the full request URL, and Gemini carries the API key
    in it as ?key=..., so strip key-like query params before the text is logged."""
    return re.sub(r"(key|token|api_key)=[^&\s'\"]+", r"\1=***", msg)


def _mark_outage() -> None:
    """First failure of an outage stamps the start time; later ones no-op so
    the timestamp always reflects when it actually began."""
    if not db.get_meta(_OUTAGE_META_KEY):
        db.set_meta(_OUTAGE_META_KEY, datetime.now(timezone.utc).isoformat())


def _mark_recovered() -> None:
    if db.get_meta(_OUTAGE_META_KEY):
        db.set_meta(_OUTAGE_META_KEY, "")


class LLMUnavailable(Exception):
    """All configured LLM gateways failed to respond (outage), not a parse error."""


def _make_client(gw: dict) -> AsyncAnthropic:
    kw = {"timeout": 120.0}
    if gw.get("base_url"):
        kw["base_url"] = gw["base_url"]
    if gw.get("auth"):
        kw["auth_token"] = gw["key"]      # Authorization: Bearer
    else:
        kw["api_key"] = gw["key"]         # x-api-key
    return AsyncAnthropic(**kw)


# (client, gateway-config) built once at import
_CLIENTS = [(_make_client(gw), gw) for gw in LLM_GATEWAYS]
_HTTP_CLIENT: httpx.AsyncClient | None = None


def _http_client() -> httpx.AsyncClient:
    """Shared async HTTP client with connection pooling for non-Anthropic LLM backends."""
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(timeout=60.0)
    return _HTTP_CLIENT

_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")
_TRANSIENT = ("500", "502", "503", "504", "529", "overload", "timeout",
              "temporarily", "connection", "internal_error", "econn", "reset")


def _extract_obj(text: str) -> dict | None:
    """Pull the first complete JSON object out of a model reply, tolerating
    ```json fences AND trailing prose/whitespace after the closing brace (some
    models, e.g. Fable, append a stray line — plain json.loads chokes on it).
    Uses raw_decode so anything after the first balanced object is ignored."""
    t = (text or "").strip()
    if t.startswith("```"):
        t = _FENCE.sub("", t).strip()
    i = t.find("{")
    if i == -1:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(t[i:])
        return obj if isinstance(obj, dict) else None
    except Exception:
        j = t.rfind("}")                       # fallback: outermost braces
        if j > i:
            try:
                return json.loads(t[i:j + 1])
            except Exception:
                return None
        return None


def _looks_like_real_reply(obj: dict, model_cls: Type[BaseModel]) -> bool:
    """False for JSON that shares NO keys with the expected schema — almost
    always a gateway-side anomaly (a WAF/error page shaped like
    {"type": "...", "title": "...", "detail": "blocked by the website owner"}
    that slipped through as a normal 200 response) rather than the model
    actually attempting to comply. A real attempt, even malformed, typically
    includes at least one expected field name."""
    return bool(set(obj.keys()) & set(model_cls.model_fields.keys()))


def _array_item_ref(spec: dict) -> str:
    """$ref of a field's array items, whether the field is a plain array or an
    Optional[array] (Pydantic v2 wraps Optional as anyOf: [array, null], so
    the array spec isn't directly at the top level in that case)."""
    candidates = [spec] + spec.get("anyOf", [])
    for c in candidates:
        if c.get("type") == "array":
            return c.get("items", {}).get("$ref", "")
    return ""


def _field_repr(name: str, spec: dict, defs: dict) -> str:
    """One field's hint text — expanded into its nested per-item fields when
    it's a list of another model (whether required or Optional), since the
    item schema lives under $defs and is otherwise invisible to the model.
    A field missing from this hint reliably gets omitted by the LLM (title
    silently vanished from every multi-event extraction this way) — so every
    field, at every nesting depth this model uses, must resolve to something
    concrete here, not just the outer field name."""
    ref = _array_item_ref(spec)
    if ref.startswith("#/$defs/"):
        item_props = defs.get(ref.rsplit("/", 1)[-1], {}).get("properties", {})
        if item_props:
            return f'"{name}": [ {{ {_field_list(item_props, defs)} }}, ... ]'
    return f'"{name}": <{spec.get("type") or (spec.get("anyOf", [{}])[0].get("type", "any"))}>'


def _field_list(props: dict, defs: dict) -> str:
    return ", ".join(_field_repr(n, s, defs) for n, s in props.items())


def _schema_hint(model_cls: Type[BaseModel]) -> str:
    """Field hint shown to the model alongside the natural-language prompt.
    Expands every field, including nested list-of-model fields (whose item
    schema lives under $defs and is invisible in .properties otherwise) —
    a field left unexpanded here is a field the LLM reliably omits."""
    schema = model_cls.model_json_schema()
    return ("Верни ТОЛЬКО валидный JSON с полями (без markdown, без пояснений):\n{ "
            + _field_list(schema.get("properties", {}), schema.get("$defs", {})) + " }")


# Only event copy opts in. Search, extraction and comments retain their own routes.
def _writer_client():
    key = os.environ.get("KLD_AIKEYS_WRITER_KEY", "").strip()
    if not key:
        return None
    # Keep credentials and retries separate from extraction and review.
    return AsyncAnthropic(base_url="https://api.aikeysforyou.com",
                          auth_token=key, timeout=16, max_retries=0)


_WRITER_CLIENT = _writer_client()
_EDITORIAL_RETRY_AT = {}
_EDITORIAL_ROUTES = {
    "write": ("sonnet", "gemini", "opus", "groq"),
    "review": ("opus", "gemini", "sonnet", "groq"),
}


async def _editorial_call(provider, system, user, model_cls, limit):
    if provider in ("groq", "gemini"):
        fn = parse_json_groq if provider == "groq" else parse_json_gemini
        return await fn(system, user, model_cls, limit, True)
    prompt = system + "\n\n" + _schema_hint(model_cls)
    primary = provider == "aikeys"
    clients = [(_WRITER_CLIENT, {"compose_model": "claude-sonnet-5-5"})] if primary else _CLIENTS
    for client, gateway in clients:
        model = gateway["compose_model"]
        now = asyncio.get_running_loop().time()
        if (not primary and provider not in model.lower()) or _EDITORIAL_RETRY_AT.get(id(client), 0) > now:
            continue
        try:
            response = await client.with_options(timeout=16 if primary else 10, max_retries=0).messages.create(
                model=model, max_tokens=max(limit, 1600) if primary else limit, system=prompt,
                messages=[{"role": "user", "content": user}])
            if primary and response.stop_reason != "end_turn":
                continue
            raw = "".join(part.text for part in response.content if part.type == "text")
            obj = _extract_obj(raw)
            if obj and _looks_like_real_reply(obj, model_cls):
                return model_cls.model_validate(obj)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            delay = 600 if status in (401, 402, 403) else 60
            _EDITORIAL_RETRY_AT[id(client)] = asyncio.get_running_loop().time() + delay
            print(f"[editorial] {model}: {type(exc).__name__}, cooldown {delay}s")
    return None


async def _editorial_json(role, system, user, model_cls, limit):
    route = _EDITORIAL_ROUTES[role]
    if role == "write" and _WRITER_CLIENT is not None:
        route = ("aikeys", *route)
    for provider in route:
        if provider in ("groq", "gemini") and not os.environ.get(provider.upper() + "_API_KEY", "").strip():
            continue
        try:
            result = await asyncio.wait_for(
                _editorial_call(provider, system, user, model_cls, limit),
                timeout={"groq": 12, "gemini": 12, "aikeys": 18}.get(provider, 22))
        except (LLMUnavailable, asyncio.TimeoutError):
            continue
        if result is None:
            continue
        if role == "write" and not (result.headline.strip() and result.body.strip()):
            continue
        print(f"[editorial] {role} {model_cls.__name__} via {provider}")
        return result
    # Failure on this route does not mean the entire extraction chain is down.
    raise LLMUnavailable(f"No usable response for {role}")


async def parse_json(system: str, user: str, model_cls: Type[T],
                     max_tokens: int = 1024, compose: bool = False, *, editorial_role: str | None = None) -> T | None:
    """Free backends first (Groq, then Gemini), falling back to the paid
    Anthropic gateway chain only if a free backend is genuinely
    unreachable/quota-exhausted (LLMUnavailable) — a bad *reply* (None) is a
    content problem, not an outage, so it's returned as-is without spending
    a call on the next backend down the chain. Groq goes first: 1000
    req/day + 200k tokens/day per model, no card — vs Gemini's 20 req/day/
    model/project. (Z.ai GLM-Flash would also be free but that account
    requires a payment method on file before the API activates at all, so
    it's not wired into this chain — see parse_json_zai if that changes.)"""
    if editorial_role:
        return await _editorial_json(editorial_role, system, user, model_cls, max_tokens)
    # LLM_FREE_FIRST=0 skips the free Groq/Gemini backends and goes straight to the
    # paid gateway chain: Groq's reasoning model needs ~45 s per extraction, the
    # gateways answer in a few seconds and have no daily request ceiling.
    free_first = os.environ.get("LLM_FREE_FIRST", "1") != "0"
    if free_first and os.environ.get("GROQ_API_KEY", "").strip():
        try:
            result = await parse_json_groq(system, user, model_cls, max_tokens, compose)
        except LLMUnavailable:
            pass  # fall through
        else:
            _mark_recovered()  # a reply came back (good or bad) — the gateway is alive
            return result
    if free_first and os.environ.get("GEMINI_API_KEY", "").strip():
        try:
            result = await parse_json_gemini(system, user, model_cls, max_tokens, compose)
        except LLMUnavailable:
            pass  # fall through to the Anthropic chain
        else:
            _mark_recovered()
            return result
    return await _parse_json_anthropic(system, user, model_cls, max_tokens, compose)


async def parse_json_tokenlavka(system: str, user: str, model_cls: Type[T], max_tokens: int = 700) -> T | None:
    """One direct request for latency-sensitive searches, without SDK retries."""
    for client, gateway in _CLIENTS:
        if urlparse(gateway.get("base_url") or "").hostname != "tokenlavka.com":
            continue
        response = await client.with_options(max_retries=0).messages.create(
            model=gateway["model"], max_tokens=max_tokens,
            system=f"{system}\n\n{_schema_hint(model_cls)}",
            messages=[{"role": "user", "content": user}],
        )
        text = "".join(block.text for block in response.content if getattr(block, "type", None) == "text")
        obj = _extract_obj(text)
        return model_cls.model_validate(obj) if obj is not None and _looks_like_real_reply(obj, model_cls) else None
    raise LLMUnavailable("TokenLavka is not configured")


async def _parse_json_anthropic(system: str, user: str, model_cls: Type[T],
                     max_tokens: int = 1024, compose: bool = False) -> T | None:
    """Try each gateway in order. Return validated model; None if a gateway
    genuinely attempted a reply (produced something schema-shaped) but it
    failed validation; raise LLMUnavailable if nothing ever came back OR if
    every attempt across every gateway was empty/schema-unrelated (e.g. a
    gateway silently stripping content after its upstream balance ran out,
    billing tokens but returning ''). The distinction matters: a genuine bad
    reply is a content problem (safe to drop), but a systemic empty-response
    pattern is an outage — callers dead-letter LLMUnavailable so nothing is
    silently lost while the gateway is broken."""
    if not _CLIENTS:
        _mark_outage()
        raise LLMUnavailable("no LLM gateways configured")
    sys_full = f"{system}\n\n{_schema_hint(model_cls)}"
    any_responded = False
    any_real_attempt = False
    last = None
    for client, gw in _CLIENTS:
        model = gw["compose_model"] if compose else gw["model"]
        for attempt in range(2):
            try:
                resp = await client.messages.create(
                    model=model, max_tokens=max_tokens, system=sys_full,
                    messages=[{"role": "user", "content": user}],
                )
            except Exception as e:
                last = e
                if any(k in str(e).lower() for k in _TRANSIENT) and attempt == 0:
                    await asyncio.sleep(1.5)
                    continue
                break  # non-transient (or retry spent) → next gateway
            any_responded = True
            _mark_recovered()  # gateway is alive and replying, whatever the content
            text = "".join(b.text for b in resp.content if getattr(b, "type", None) == "text")
            obj = _extract_obj(text)
            if obj is None or not _looks_like_real_reply(obj, model_cls):
                # gateway-side anomaly (e.g. a WAF block page returned as a
                # normal 200) rather than the model actually replying — this
                # has been observed to be intermittent, not deterministic per
                # input, so retry like a transient error instead of giving up
                last = f"no JSON object in reply: {text[:120]!r}" if obj is None \
                    else f"reply doesn't match schema at all (gateway anomaly?): {text[:120]!r}"
                if attempt == 0:
                    await asyncio.sleep(1.5)
                    continue
                break
            any_real_attempt = True  # schema-shaped object, even if it fails to validate below
            try:
                return model_cls.model_validate(obj)
            except Exception as ve:
                last = ve
                break  # gateway alive, real attempt, but bad JSON → try next gateway
    if any_real_attempt:
        print(f"[llm] unusable output from all gateways: {last}")
        return None
    if any_responded:
        print(f"[llm] all gateways responded but never produced a real reply "
              f"(empty/schema-unrelated every time) — treating as outage: {last}")
    _mark_outage()
    raise LLMUnavailable(str(last)[:160])


_GEMINI_DEFAULT_MODELS = {False: "gemini-2.5-flash", True: "gemini-2.5-flash"}


def _gemini_model(compose: bool) -> str:
    env_key = "GEMINI_COMPOSE_MODEL" if compose else "GEMINI_MODEL"
    return os.environ.get(env_key, "").strip() or _GEMINI_DEFAULT_MODELS[compose]


async def _gemini_call(system: str, user: str, model: str, max_tokens: int, api_key: str) -> str:
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{model}:generateContent?key={api_key}")
    payload = {
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "systemInstruction": {"parts": [{"text": system}]},
        "generationConfig": {
            "responseMimeType": "application/json",
            "maxOutputTokens": max_tokens,
            # Gemini 2.5 models reason internally by default, and that
            # "thinking" also draws from maxOutputTokens — with a small
            # budget (matched to Claude's, which has no such split) that
            # left little or nothing for the actual JSON, silently
            # truncating/empty-ing the reply. Disabling it makes the full
            # budget available to the actual answer, which is all this
            # structured-extraction task needs.
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    resp = await _http_client().post(url, json=payload)
    resp.raise_for_status()
    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        feedback = data.get("promptFeedback", {})
        raise RuntimeError(f"no candidates (promptFeedback={feedback})")
    cand = candidates[0]
    finish_reason = cand.get("finishReason")
    parts = cand.get("content", {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts)
    if not text and finish_reason and finish_reason != "STOP":
        raise RuntimeError(f"empty reply, finishReason={finish_reason}")
    return text


async def parse_json_gemini(system: str, user: str, model_cls: Type[T],
                            max_tokens: int = 1024, compose: bool = False) -> T | None:
    """Experimental Gemini-backed twin of parse_json — same prompts (system +
    _schema_hint), same Pydantic validation, only the underlying model and
    transport differ (Gemini's own responseMimeType=json mode instead of the
    Anthropic-gateway chain above). For side-by-side comparison against the
    production path (see compare_llm_backends.py) — NOT wired into
    normalizer.py/composer.py's actual call sites, which still use parse_json
    unconditionally. Mirrors parse_json's contract: raises LLMUnavailable if
    the call itself fails (network/auth/quota), returns None if it replied
    but the content didn't parse/validate."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise LLMUnavailable("no GEMINI_API_KEY configured")
    sys_full = f"{system}\n\n{_schema_hint(model_cls)}"
    model = _gemini_model(compose)
    try:
        text = await _gemini_call(sys_full, user, model, max_tokens, api_key)
    except Exception as e:
        raise LLMUnavailable(_redact(str(e))[:160]) from e
    obj = _extract_obj(text)
    if obj is None or not _looks_like_real_reply(obj, model_cls):
        return None
    try:
        return model_cls.model_validate(obj)
    except Exception:
        return None


_ZAI_DEFAULT_MODELS = {False: "glm-4.7-flash", True: "glm-4.7-flash"}


def _zai_model(compose: bool) -> str:
    env_key = "ZAI_COMPOSE_MODEL" if compose else "ZAI_MODEL"
    return os.environ.get(env_key, "").strip() or _ZAI_DEFAULT_MODELS[compose]


async def _zai_call(system: str, user: str, model: str, max_tokens: int, api_key: str) -> str:
    """Z.ai (Zhipu GLM) — OpenAI-compatible chat completions. GLM-4.7-Flash/
    GLM-4.5-Flash are permanently free (no daily cap, just 1 concurrent
    request), unlike Gemini's 20 req/day/model/project free tier."""
    url = "https://api.z.ai/api/paas/v4/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {api_key}"}
    resp = await _http_client().post(url, json=payload, headers=headers)
    resp.raise_for_status()
    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"no choices in reply: {str(data)[:200]}")
    return choices[0].get("message", {}).get("content", "") or ""


async def parse_json_zai(system: str, user: str, model_cls: Type[T],
                         max_tokens: int = 1024, compose: bool = False) -> T | None:
    """Z.ai-backed twin of parse_json_gemini — same contract: raises
    LLMUnavailable on a failed call, returns None on an unparseable/invalid
    reply."""
    api_key = os.environ.get("ZAI_API_KEY", "").strip()
    if not api_key:
        raise LLMUnavailable("no ZAI_API_KEY configured")
    sys_full = f"{system}\n\n{_schema_hint(model_cls)}"
    model = _zai_model(compose)
    try:
        text = await _zai_call(sys_full, user, model, max_tokens, api_key)
    except Exception as e:
        raise LLMUnavailable(_redact(str(e))[:160]) from e
    obj = _extract_obj(text)
    if obj is None or not _looks_like_real_reply(obj, model_cls):
        return None
    try:
        return model_cls.model_validate(obj)
    except Exception:
        return None


_GROQ_DEFAULT_MODELS = {False: "openai/gpt-oss-120b", True: "openai/gpt-oss-120b"}


def _groq_model(compose: bool) -> str:
    env_key = "GROQ_COMPOSE_MODEL" if compose else "GROQ_MODEL"
    return os.environ.get(env_key, "").strip() or _GROQ_DEFAULT_MODELS[compose]


async def _groq_call(system: str, user: str, model: str, max_tokens: int, api_key: str) -> str:
    """Groq — OpenAI-compatible chat completions. No-card free tier: 1000
    req/day + 200k tokens/day per model, but a much tighter per-MINUTE token
    bucket (observed: 8000 tokens/min) — a burst of calls (e.g. a digest
    message chunked into a dozen sub-events) blows through that in seconds.
    Real incident: a 13-event digest during catchup's backfill exhausted the
    per-minute bucket and cascaded 370/426 calls down to the dead paid
    fallback. On 429, back off using the response's own reset hint (falling
    back to Retry-After, then a flat guess) and retry twice before giving up
    to the next backend — short waits (~seconds) are worth it since the
    alternative is silently losing most of a batch run."""
    url = "https://api.groq.com/openai/v1/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {api_key}"}
    client = _http_client()
    for attempt in range(3):
        resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code == 429 and attempt < 2:
            wait = _parse_retry_seconds(resp.headers) or 5.0
            await asyncio.sleep(min(wait, 30.0))
            continue
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"no choices in reply: {str(data)[:200]}")
        return choices[0].get("message", {}).get("content", "") or ""
    raise RuntimeError("Groq rate-limited after retries")


def _parse_retry_seconds(headers: dict) -> float | None:
    """Groq's own reset hints ('11.122s', '1h14m52.8s') take priority over the
    generic Retry-After header since they're per-bucket (tokens vs requests)
    and usually far shorter than a flat guess would be."""
    for key in ("x-ratelimit-reset-tokens", "x-ratelimit-reset-requests", "retry-after"):
        val = headers.get(key)
        if not val:
            continue
        if val.replace(".", "", 1).isdigit():
            return float(val)
        m = re.match(r"(?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?", val)
        if m and any(m.groups()):
            h, mi, s = (float(g) if g else 0.0 for g in m.groups())
            return h * 3600 + mi * 60 + s
    return None


async def parse_json_groq(system: str, user: str, model_cls: Type[T],
                          max_tokens: int = 1024, compose: bool = False) -> T | None:
    """Groq-backed twin of parse_json_gemini/parse_json_zai — same contract:
    raises LLMUnavailable on a failed call, returns None on an unparseable/
    invalid reply."""
    api_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not api_key:
        raise LLMUnavailable("no GROQ_API_KEY configured")
    sys_full = f"{system}\n\n{_schema_hint(model_cls)}"
    model = _groq_model(compose)
    try:
        text = await _groq_call(sys_full, user, model, max_tokens, api_key)
    except Exception as e:
        raise LLMUnavailable(_redact(str(e))[:160]) from e
    obj = _extract_obj(text)
    if obj is None or not _looks_like_real_reply(obj, model_cls):
        return None
    try:
        return model_cls.model_validate(obj)
    except Exception:
        return None
