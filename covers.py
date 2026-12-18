"""Generate editorial covers & roundup card albums via Nano Banana (Gemini Image API) or OpenAI fallback."""
import asyncio
import base64
from io import BytesIO
import os
from pathlib import Path
import textwrap
from uuid import uuid4

import httpx

from config import MEDIA_DIR

_DEFAULT_GEMINI_IMAGE_MODEL = "gemini-2.5-flash-image"


def _backends() -> list[str]:
    """Ordered list of configured AI image backends to try (first working wins)."""
    preferred = os.environ.get("COVER_BACKEND", "").strip().lower()
    has_gemini = bool(os.environ.get("GEMINI_API_KEY", "").strip())
    has_openai = bool(os.environ.get("OPENAI_API_KEY", "").strip())
    order: list[str] = []
    if preferred == "gemini":
        if has_gemini:
            order.append("gemini")
        if has_openai:
            order.append("openai")
    else:
        if has_openai:
            order.append("openai")
        if has_gemini:
            order.append("gemini")
    return order


def backend() -> str | None:
    """Return primary active cover backend ('openai' or 'gemini'), or None."""
    b = _backends()
    return b[0] if b else None


def configured() -> bool:
    return backend() is not None


def preview_path(event_id: int) -> Path:
    return MEDIA_DIR / "generated" / f"event-{event_id}.jpg"


def roundup_path(slug: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in slug)[:60]
    return MEDIA_DIR / "generated" / f"roundup-{safe}.jpg"


def _to_jpeg(raw: bytes) -> bytes:
    """Validate and normalize image bytes to JPEG so Telegram always treats it as a photo."""
    from PIL import Image

    img = Image.open(BytesIO(raw)).convert("RGB")
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=90)
    data = buf.getvalue()
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        raise ValueError("Image conversion produced invalid JPEG data")
    return data


async def _generate_gemini(prompt: str) -> bytes:
    """Generate an image using Gemini Image Generation (Nano Banana)."""
    key = os.environ["GEMINI_API_KEY"].strip()
    model = os.environ.get("GEMINI_IMAGE_MODEL", _DEFAULT_GEMINI_IMAGE_MODEL).strip() or _DEFAULT_GEMINI_IMAGE_MODEL
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
        },
    }
    async with httpx.AsyncClient(timeout=180, follow_redirects=False) as client:
        response = await client.post(
            url,
            headers={"x-goog-api-key": key},
            json=payload,
        )
        response.raise_for_status()
        body = response.json()
    for cand in body.get("candidates") or []:
        parts = cand.get("content", {}).get("parts") or []
        for part in parts:
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                raw = base64.b64decode(inline["data"], validate=True)
                return _to_jpeg(raw)
    raise ValueError("Gemini Image API returned no image data")


async def _generate_openai(prompt: str, *, portrait: bool = False) -> bytes:
    key = os.environ["OPENAI_API_KEY"].strip()
    model = os.environ.get("OPENAI_IMAGE_MODEL", "gpt-image-2.6-flare").strip()
    size = "1024x1536" if portrait else "1536x1024"
    async with httpx.AsyncClient(timeout=180, follow_redirects=False) as client:
        response = await client.post(
            "https://api.openai.com/v1/images/generations",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": model, "prompt": prompt, "quality": "medium",
                "size": size, "output_format": "jpeg",
            },
        )
        response.raise_for_status()
        data = base64.b64decode(response.json()["data"][0]["b64_json"], validate=True)
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        raise ValueError("Image API returned invalid JPEG data")
    return data


async def _generate_ai(prompt: str, *, portrait: bool = False) -> bytes:
    """Try each configured AI image backend in order (e.g. OpenAI -> Gemini Nano Banana)."""
    last_err: Exception | None = None
    for b in _backends():
        try:
            if b == "openai":
                return await _generate_openai(prompt, portrait=portrait)
            return await _generate_gemini(prompt)
        except Exception as exc:
            last_err = exc
            print(f"[covers] backend {b} failed: {type(exc).__name__}")
    raise last_err or RuntimeError("No image generation backend configured")


async def _render_to_file(prompt: str, path: Path) -> Path:
    data = await _generate_ai(prompt, portrait=False)

    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f".{path.stem}-{uuid4().hex}.jpg")
    try:
        staging.write_bytes(data)
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)
    return path


async def generate(event_id: int, event: dict) -> Path:
    title = (event.get("headline") or event.get("title") or "")[:300]
    category = (event.get("category") or "")[:80]
    prompt = (
        "Make a wide 16:9 editorial poster illustration for a Kaliningrad independent culture guide. "
        "Use a bold, tactile risograph / screenprint style with warm Baltic tones and one recognizable "
        "object that evokes the topic. This is an illustrated concept, not a documentary photo. "
        "Do not add any text, letters, logos, watermarks, performers' likenesses, or a literal venue facade. "
        f"Event subject: {title}. Category: {category}."
    )
    return await _render_to_file(prompt, preview_path(event_id))


async def generate_roundup_cover(slug: str, theme: str, items: list[dict]) -> Path:
    """Generate a bespoke editorial cover for a curated roundup post (e.g. weekend top or free events)."""
    path = roundup_path(slug)
    if path.is_file():
        return path
    topics = ", ".join(
        (ev.get("headline") or ev.get("title") or "")[:60]
        for ev in items[:5]
        if (ev.get("headline") or ev.get("title"))
    )
    prompt = (
        "Create a stylish wide 16:9 editorial magazine illustration for a Kaliningrad city culture digest. "
        "Modern tactile risograph / linocut poster aesthetic, Baltic amber, deep navy, and cream palette, "
        "playful geometric collage of cultural motifs inspired by the lineup. "
        "STRICTLY NO TEXT, NO LETTERS, NO NUMBERS, NO LOGOS, NO WATERMARKS. "
        f"Digest theme: {theme}. Featured topics: {topics}."
    )
    return await _render_to_file(prompt, path)


def card_path(slug: str, event_id: int) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in slug)[:40]
    return MEDIA_DIR / "generated" / f"card-{safe}-{event_id}.jpg"


def _load_font(size: int, *, bold: bool = False):
    from PIL import ImageFont

    candidates = (
        (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/segoeuib.ttf",
        )
        if bold else (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/segoeui.ttf",
        )
    )
    for fp in candidates:
        if Path(fp).is_file():
            try:
                return ImageFont.truetype(fp, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _compose_poster_card(bg_bytes: bytes, ev: dict, index: int, total: int, badge_label: str = "") -> bytes:
    """Overlay crisp Cyrillic editorial typography onto a Nano Banana background image (1080x1350, 4:5)."""
    from PIL import Image, ImageDraw
    import render

    W, H = 1080, 1350
    img = Image.open(BytesIO(bg_bytes)).convert("RGB")
    # Center-crop & resize to 4:5 poster aspect ratio
    src_w, src_h = img.size
    target_ratio = W / H
    src_ratio = src_w / max(1, src_h)
    if src_ratio > target_ratio:
        new_w = int(src_h * target_ratio)
        left = (src_w - new_w) // 2
        img = img.crop((left, 0, left + new_w, src_h))
    else:
        new_h = int(src_w / target_ratio)
        top = (src_h - new_h) // 2
        img = img.crop((0, top, src_w, top + new_h))
    img = img.resize((W, H), Image.Resampling.LANCZOS).convert("RGBA")

    # Subtle top vignette + strong bottom gradient for high-contrast text legibility
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    for y in range(220):
        alpha = int(130 * (1 - y / 220) ** 1.6)
        odraw.line([(0, y), (W, y)], fill=(12, 16, 26, alpha))
    grad_start = int(H * 0.44)
    for y in range(grad_start, H):
        t = (y - grad_start) / (H - grad_start)
        alpha = int(242 * (t ** 1.45))
        odraw.line([(0, y), (W, y)], fill=(10, 14, 24, alpha))
    img = Image.alpha_composite(img, overlay)
    draw = ImageDraw.Draw(img)

    f_pill = _load_font(28, bold=True)
    f_meta = _load_font(30, bold=True)
    f_title = _load_font(56, bold=True)
    f_place = _load_font(32, bold=False)
    f_brand = _load_font(24, bold=True)

    pad = 64

    # Top-left pill: "01 / 05 · КАТЕГОРИЯ"
    cat = (ev.get("category") or "событие").upper()
    left_pill = f"{index:02d} / {total:02d}  ·  {cat}"
    lb = draw.textbbox((0, 0), left_pill, font=f_pill)
    lw, lh = lb[2] - lb[0], lb[3] - lb[1]
    draw.rounded_rectangle(
        [pad, pad, pad + lw + 40, pad + lh + 26],
        radius=28, fill=(14, 19, 32, 195), outline=(255, 255, 255, 55), width=2,
    )
    draw.text((pad + 20, pad + 12), left_pill, font=f_pill, fill=(245, 247, 250, 255))

    # Top-right pill: price or badge ("БЕСПЛАТНО" / "500 ₽" / badge_label)
    right_pill = (badge_label or ev.get("price") or "").strip()
    if right_pill:
        right_pill = right_pill[:22].upper()
        is_free = render.is_free_event(ev)
        bg_col = (34, 160, 107, 225) if is_free else (238, 165, 54, 230)
        fg_col = (255, 255, 255, 255) if is_free else (18, 22, 30, 255)
        rb = draw.textbbox((0, 0), right_pill, font=f_pill)
        rw, rh = rb[2] - rb[0], rb[3] - rb[1]
        rx1 = W - pad - rw - 40
        draw.rounded_rectangle([rx1, pad, W - pad, pad + rh + 26], radius=28, fill=bg_col)
        draw.text((rx1 + 20, pad + 12), right_pill, font=f_pill, fill=fg_col)

    # Bottom typography stack (measured from bottom up so it never clips)
    brand_text = "НИШЕВЫЙ КАЛИНИНГРАД"
    brand_y = H - pad - 28
    draw.text((pad, brand_y), brand_text, font=f_brand, fill=(168, 178, 194, 210))

    place_str = (ev.get("place") or "").strip()
    cur_y = brand_y - 26
    if place_str:
        place_lines = textwrap.wrap(place_str, width=38)[:2]
        for pl in reversed(place_lines):
            pb = draw.textbbox((0, 0), pl, font=f_place)
            cur_y -= (pb[3] - pb[1]) + 10
            draw.text((pad, cur_y), pl, font=f_place, fill=(214, 220, 230, 245))
        cur_y -= 18

    title_raw = (ev.get("headline") or ev.get("title") or "Событие").strip()
    title_lines = textwrap.wrap(title_raw, width=22)[:3]
    for tl in reversed(title_lines):
        tb = draw.textbbox((0, 0), tl, font=f_title)
        cur_y -= (tb[3] - tb[1]) + 14
        draw.text((pad, cur_y), tl, font=f_title, fill=(255, 255, 255, 255))

    when_str = render.human_range(ev.get("date"), ev.get("date_end"), ev.get("time")).upper()
    wb = draw.textbbox((0, 0), when_str, font=f_meta)
    when_y = cur_y - (wb[3] - wb[1]) - 24
    draw.text((pad, when_y), when_str, font=f_meta, fill=(245, 180, 68, 255))

    out = BytesIO()
    img.convert("RGB").save(out, format="JPEG", quality=91)
    return out.getvalue()


_CAT_PALETTES = {
    "вечеринка/бар": ((26, 16, 52), (168, 42, 92), (245, 180, 68)),
    "концерт/музыка": ((18, 28, 62), (186, 68, 48), (245, 198, 92)),
    "киноклуб": ((16, 24, 38), (58, 92, 134), (240, 178, 72)),
    "выставка": ((30, 34, 42), (118, 88, 64), (235, 194, 120)),
    "настолки": ((22, 46, 54), (62, 132, 120), (245, 186, 82)),
    "лекция/мастер-класс": ((24, 38, 66), (78, 114, 162), (245, 190, 90)),
    "стендап/комедия": ((42, 20, 44), (192, 74, 58), (250, 202, 86)),
    "спорт/актив": ((16, 48, 58), (44, 138, 148), (245, 194, 78)),
}


def _procedural_poster_bg(ev: dict) -> bytes:
    """Crisp editorial geometric background (1080x1350) when neither AI image API nor source photo is available."""
    from PIL import Image, ImageDraw

    W, H = 1080, 1350
    c1, c2, acc = _CAT_PALETTES.get(ev.get("category") or "", ((18, 28, 48), (64, 96, 132), (245, 180, 68)))
    img = Image.new("RGBA", (W, H), (*c1, 255))
    draw = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        r = int(c1[0] + (c2[0] - c1[0]) * t)
        g = int(c1[1] + (c2[1] - c1[1]) * t)
        b = int(c1[2] + (c2[2] - c1[2]) * t)
        draw.line([(0, y), (W, y)], fill=(r, g, b, 255))
    # Minimalist geometric Baltic sun / arch motif in the upper composition
    draw.ellipse([W - 440, -120, W + 160, 480], fill=(*acc, 52))
    draw.ellipse([140, 200, 940, 1000], outline=(255, 255, 255, 28), width=4)
    draw.ellipse([260, 320, 820, 880], fill=(*acc, 28))
    buf = BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=90)
    return buf.getvalue()


async def generate_roundup_card(slug: str, ev: dict, index: int, total: int, *,
                                theme: str = "", force: bool = False) -> Path:
    """Generate a single stylized 4:5 editorial card for an event inside a roundup album.
    Tries Nano Banana / OpenAI first; falls back to the event's own photo or a
    cohesive Baltic geometric poster background so albums always render cleanly."""
    path = card_path(slug, ev["id"])
    if path.is_file() and not force:
        return path
    bg: bytes | None = None
    if _backends():
        title = (ev.get("headline") or ev.get("title") or "")[:240]
        category = (ev.get("category") or "")[:80]
        summary = (ev.get("summary") or "")[:220]
        prompt = (
            "Create a vertical 4:5 editorial magazine poster illustration for a Kaliningrad independent culture guide. "
            "Cohesive art-house risograph and tactile screenprint aesthetic: warm Baltic amber, deep midnight blue, "
            "terracotta and cream palette, rich paper grain, bold minimal composition with one iconic visual metaphor "
            "for this specific event in the upper two-thirds of the frame, leaving calm darker space at the bottom. "
            "STRICTLY NO TEXT, NO LETTERS, NO NUMBERS, NO LOGOS, NO WATERMARKS, NO FACES OF REAL CELEBRITIES. "
            f"Collection: {theme}. Event: {title}. Category: {category}. Mood/details: {summary}."
        )
        try:
            bg = await _generate_ai(prompt, portrait=True)
        except Exception as exc:
            print(f"[covers] AI image fallback for #{ev.get('id')}: {type(exc).__name__}")
            bg = None

    if bg is None:
        mp = ev.get("media_path")
        if mp and Path(mp).is_file():
            try:
                bg = Path(mp).read_bytes()
            except OSError:
                bg = None
    if bg is None:
        bg = _procedural_poster_bg(ev)

    card_bytes = _compose_poster_card(bg, ev, index, total)
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f".{path.stem}-{uuid4().hex}.jpg")
    try:
        staging.write_bytes(card_bytes)
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)
    return path


async def generate_roundup_album(slug: str, theme: str, items: list[dict], *,
                                 force: bool = False) -> list[Path]:
    """Generate a cohesive set of stylized poster cards (1 per event, up to 5) via Nano Banana."""
    chosen = items[:5]
    total = len(chosen)
    sem = asyncio.Semaphore(3)

    async def _one(idx: int, ev: dict) -> Path | None:
        async with sem:
            try:
                return await generate_roundup_card(slug, ev, idx, total, theme=theme, force=force)
            except Exception as exc:
                print(f"[covers] roundup card #{ev.get('id')} failed: {type(exc).__name__}")
                return None

    results = await asyncio.gather(*(_one(i, ev) for i, ev in enumerate(chosen, 1)))
    return [p for p in results if p is not None and p.is_file()]
