"""
Fetch the plain text of a telegra.ph article.

Aggregator sources (e.g. @kenigevents) post daily digests where each event is
just a title + a link to a telegra.ph page — the real details (time, venue,
price, how-to-register) live in the article, not the Telegram message. This
pulls that article text so the normalizer sees the full event.
"""

import re
from pathlib import Path

import httpx

_TG_RE = re.compile(r"https?://telegra\.ph/[\w\-/%.]+", re.I)
_HTTP_CLIENT: httpx.AsyncClient | None = None


def _http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(timeout=15.0)
    return _HTTP_CLIENT


def extract_urls(message: str | None, entities=None) -> list[str]:
    """All telegra.ph links in a post — from the visible text AND from hidden
    hyperlink entities (buttons/inline links). De-duplicated, order-preserving."""
    seen, out = set(), []
    for u in _TG_RE.findall(message or ""):
        if u not in seen:
            seen.add(u)
            out.append(u)
    for e in (entities or []):
        u = getattr(e, "url", None)
        if u and "telegra.ph/" in u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _flatten(nodes) -> str:
    parts = []
    for n in nodes:
        if isinstance(n, str):
            parts.append(n)
        elif isinstance(n, dict):
            parts.append(_flatten(n.get("children", [])))
            if n.get("tag") in ("p", "h3", "h4", "li", "br"):
                parts.append("\n")
    return "".join(parts)


async def fetch_text(url: str, timeout: float = 15.0) -> str | None:
    """Article title + body as plain text via the telegra.ph API, or None."""
    try:
        path = url.split("telegra.ph/")[-1].split("?")[0].strip("/")
        r = await _http_client().get(f"https://api.telegra.ph/getPage/{path}",
                                     params={"return_content": "true"}, timeout=timeout)
        j = r.json()
        if not j.get("ok"):
            return None
        res = j["result"]
        text = f"{res.get('title') or ''}\n{_flatten(res.get('content', []))}".strip()
        return text or None
    except Exception:
        return None


def _first_image_src(nodes) -> str | None:
    for n in nodes:
        if not isinstance(n, dict):
            continue
        if n.get("tag") in ("img", "figure"):
            src = n.get("attrs", {}).get("src")
            if src:
                return src
        found = _first_image_src(n.get("children", []) or [])
        if found:
            return found
    return None


async def fetch_image_url(url: str, timeout: float = 15.0) -> str | None:
    """URL of the first image embedded in a telegra.ph article, or None —
    articles from digest-style aggregators (kenigevents et al.) often carry
    the event's only photo here, with nothing attached to the Telegram
    message itself."""
    try:
        path = url.split("telegra.ph/")[-1].split("?")[0].strip("/")
        r = await _http_client().get(f"https://api.telegra.ph/getPage/{path}",
                                     params={"return_content": "true"}, timeout=timeout)
        j = r.json()
        if not j.get("ok"):
            return None
        src = _first_image_src(j["result"].get("content", []))
        if not src:
            return None
        return "https://telegra.ph" + src if src.startswith("/") else src
    except Exception:
        return None


async def download_image(url: str, dest_dir, timeout: float = 15.0) -> str | None:
    """Fetch a telegra.ph article's first image and save it under dest_dir,
    returning the local path (matching how every other media_path in this
    codebase is a local file, not a remote URL) — or None on any failure."""
    img_url = await fetch_image_url(url, timeout)
    if not img_url:
        return None
    try:
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(exist_ok=True)
        stem = re.sub(r"[^a-zA-Z0-9_]", "_", Path(img_url.split("?")[0]).stem)[:50]
        # always save as .jpg regardless of the source format (often .webp) —
        # Telegram tends to treat a .webp attachment as a static sticker
        # instead of a normal photo, which is not what a channel post wants.
        dest = dest_dir / f"tgph_{stem}.jpg"
        if dest.exists():
            return str(dest)
        r = await _http_client().get(img_url, timeout=timeout)
        r.raise_for_status()
        raw = r.content
        from io import BytesIO
        from PIL import Image
        img = Image.open(BytesIO(raw)).convert("RGB")
        img.save(dest, "JPEG", quality=90)
        return str(dest)
    except Exception:
        return None
