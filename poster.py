"""
Render the weekly "Афиша недели" as a shareable image (SVG -> PNG), not just
the text digest. Pure/testable: takes the same rows render.digest_text() uses.

Visual content travels better on reposts (VK, Threads, ad creatives) than a
wall of text, so this runs alongside the text digest for the weekly snapshot.

Canvas height is computed from content (never truncates the week) — one day
with a lot going on just makes a taller card, not a cut-off list.
"""

import base64
import html
from io import BytesIO
from pathlib import Path

import cairosvg

import render
from config import CITY

W = 1080
HEADER_H = 260      # top branding block, fixed
FOOTER_H = 130       # bottom CTA block, fixed
MARGIN_X = 56
CARD_PAD = 28        # inner padding of each day-card
CARD_GAP = 26         # space between day-cards
ROW_H = 58
DAY_TITLE_H = 56

_CAT_COLOR = {
    "разговорный клуб": "#e0725a", "настолки": "#e0a83a", "шахматы": "#9aa0a6",
    "киноклуб": "#6c7ae0", "вечеринка/бар": "#c04fb0", "концерт/музыка": "#4fb0c0",
    "стендап/комедия": "#e0c23a", "квиз": "#8a5ae0", "лекция/мастер-класс": "#4fa06a",
    "выставка": "#b06fe0", "ярмарка/маркет": "#e0973a", "фестиваль": "#e04f6f",
    "экскурсия": "#3aa0a0", "танцы": "#e04fa0", "спорт/актив": "#4fc06f",
    "выезд/поездка": "#3a8ae0", "нетворкинг": "#6f8ae0", "детское": "#e0a0c0",
    "волонтёрство": "#6fb04f", "другое": "#9aa0a6",
}


def _esc(s: str) -> str:
    return html.escape(s or "", quote=True)


def _fit(s: str, limit: int) -> str:
    s = s or ""
    return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"


def _group_by_day(rows: list) -> list[tuple[str, list[dict]]]:
    groups: list[tuple[str, list[dict]]] = []
    for ev in rows:
        if groups and groups[-1][0] == ev["date"]:
            groups[-1][1].append(ev)
        else:
            groups.append((ev["date"], [ev]))
    return groups


def build_svg(rows: list) -> str:
    inner_w = W - 2 * MARGIN_X

    if not rows:
        H = HEADER_H + 140 + FOOTER_H
        return _wrap(H, [
            f'<text x="{MARGIN_X}" y="{HEADER_H + 60}" fill="#8fa3ad" font-size="34">'
            f'Пока пусто — загляни в канал позже.</text>'
        ])

    groups = _group_by_day(rows)

    # ---- pass 1: compute geometry (each day's card top/height) ------------
    cards = []  # (day_label, card_top, card_h, events)
    y = HEADER_H + 20
    for day, evs in groups:
        card_h = CARD_PAD + DAY_TITLE_H + len(evs) * ROW_H + CARD_PAD - 10
        cards.append((day, y, card_h, evs))
        y += card_h + CARD_GAP
    content_bottom = y - CARD_GAP
    H = content_bottom + FOOTER_H + 30

    # ---- pass 2: emit ------------------------------------------------------
    body = []
    for day, top, card_h, evs in cards:
        body.append(f'<rect x="{MARGIN_X}" y="{top}" width="{inner_w}" height="{card_h}" '
                    f'rx="20" fill="#152a3a" fill-opacity="0.65" stroke="#274155" stroke-width="1.5"/>')
        ty = top + CARD_PAD + 30
        body.append(f'<text x="{MARGIN_X + 26}" y="{ty}" fill="#4fd0d0" font-size="28" '
                    f'font-weight="bold" letter-spacing="1">{_esc(render.human_date(day).upper())}</text>')
        ey = ty + DAY_TITLE_H - 8
        for ev in evs:
            color = _CAT_COLOR.get(ev.get("category"), "#9aa0a6")
            t = ev.get("time") or ""
            title = _fit(ev.get("headline") or ev["title"], 40)
            body.append(f'<rect x="{MARGIN_X + 26}" y="{ey - 24}" width="7" height="30" rx="3.5" '
                        f'fill="{color}"/>')
            if t:
                body.append(f'<text x="{MARGIN_X + 50}" y="{ey}" fill="#8fd0d0" font-size="27" '
                            f'font-family="DejaVu Sans Mono, monospace">{_esc(t)}</text>')
            body.append(f'<text x="{MARGIN_X + 150}" y="{ey}" fill="#eef2f4" font-size="29">'
                        f'{_esc(title)}</text>')
            ey += ROW_H

    return _wrap(H, body)


def _wrap(H: int, body_parts: list) -> str:
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
             f'viewBox="0 0 {W} {H}" font-family="DejaVu Sans, Noto Color Emoji, sans-serif">']
    header = Path(__file__).with_name("assets") / "weekly-header.jpg"
    artwork = ""
    if header.is_file():
        data = base64.b64encode(header.read_bytes()).decode("ascii")
        artwork = (f'<image x="0" y="0" width="{W}" height="{HEADER_H}" '
                   f'xlink:href="data:image/jpeg;base64,{data}"/>'
                   f'<rect width="{W}" height="{HEADER_H}" fill="url(#headerShade)"/>')
    parts[0] = parts[0].replace("<svg ", '<svg xmlns:xlink="http://www.w3.org/1999/xlink" ', 1)
    parts.append(f'''
    <defs>
      <linearGradient id="bg" x1="0" y1="0" x2="0.3" y2="1">
        <stop offset="0%" stop-color="#0f1b2d"/>
        <stop offset="100%" stop-color="#132a33"/>
      </linearGradient>
      <linearGradient id="headerShade">
        <stop offset="0%" stop-color="#0f1b2d" stop-opacity="1"/>
        <stop offset="64%" stop-color="#0f1b2d" stop-opacity="0.73"/>
        <stop offset="100%" stop-color="#0f1b2d" stop-opacity="0.1"/>
      </linearGradient>
    </defs>
    <rect width="{W}" height="{H}" fill="url(#bg)"/>
    {artwork}
    <rect x="0" y="0" width="{W}" height="10" fill="#e0a83a"/>
    <text x="{MARGIN_X}" y="120" fill="#e0a83a" font-size="30" font-weight="bold"
          letter-spacing="4">НИШЕВЫЙ {html.escape(CITY.upper())}</text>
    <text x="{MARGIN_X}" y="200" fill="#ffffff" font-size="64" font-weight="bold">Афиша недели</text>
    <line x1="{MARGIN_X}" y1="230" x2="{W - MARGIN_X}" y2="230" stroke="#2a3f4d" stroke-width="2"/>
    ''')
    parts.extend(body_parts)
    parts.append(f'''
    <rect x="0" y="{H - FOOTER_H}" width="{W}" height="{FOOTER_H}" fill="#0a1420"/>
    <text x="{MARGIN_X}" y="{H - FOOTER_H / 2 + 14}" fill="#e0a83a" font-size="40"
          font-weight="bold">t.me/niche_kld</text>
    <text x="{W - MARGIN_X}" y="{H - FOOTER_H / 2 + 14}" fill="#8fa3ad" font-size="27"
          text-anchor="end">не гранды — а то, что рядом</text>
    </svg>''')
    return "".join(parts)


AD_W, AD_H = 1080, 1350
AD_HEADER_H = 360
AD_FOOTER_H = 140


def _pick_diverse(rows: list, cap: int = 6) -> list:
    """One real upcoming event per distinct category (first seen), up to cap —
    for a teaser ad the POINT is breadth ("look how varied this is"), not an
    exhaustive list, so duplicate categories add nothing and are skipped.
    "другое" is a catch-all bucket, not a real niche — showing it undercuts the
    "specific, varied niches" pitch, so it's excluded here (it's fine in the
    full weekly poster, just not in the ad)."""
    seen, out = set(), []
    for ev in rows:
        cat = ev.get("category")
        if cat == "другое" or cat in seen:
            continue
        seen.add(cat)
        out.append(ev)
        if len(out) >= cap:
            break
    return out


def build_ad_svg(rows: list) -> str:
    picks = _pick_diverse(rows, 6)
    body_top = AD_HEADER_H + 20
    body_bottom = AD_H - AD_FOOTER_H - 20
    n = max(len(picks), 1)
    slot_h = (body_bottom - body_top) / n

    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{AD_W}" height="{AD_H}" '
             f'viewBox="0 0 {AD_W} {AD_H}" font-family="DejaVu Sans, Noto Color Emoji, sans-serif">']
    parts.append(f'''
    <defs>
      <linearGradient id="bg" x1="0" y1="0" x2="0.3" y2="1">
        <stop offset="0%" stop-color="#0f1b2d"/>
        <stop offset="100%" stop-color="#132a33"/>
      </linearGradient>
    </defs>
    <rect width="{AD_W}" height="{AD_H}" fill="url(#bg)"/>
    <rect x="0" y="0" width="{AD_W}" height="10" fill="#e0a83a"/>
    <text x="{MARGIN_X}" y="80" fill="#e0a83a" font-size="28" font-weight="bold"
          letter-spacing="4">НИШЕВЫЙ {html.escape(CITY.upper())}</text>
    <text x="{MARGIN_X}" y="160" fill="#ffffff" font-size="52" font-weight="bold">Не гранды —</text>
    <text x="{MARGIN_X}" y="222" fill="#ffffff" font-size="52" font-weight="bold">а то, что рядом</text>
    <text x="{MARGIN_X}" y="270" fill="#8fd0d0" font-size="27">120+ источников · Калининград и область</text>
    <line x1="{MARGIN_X}" y1="300" x2="{AD_W - MARGIN_X}" y2="300" stroke="#2a3f4d" stroke-width="2"/>
    ''')

    for i, ev in enumerate(picks):
        top = body_top + i * slot_h
        color = _CAT_COLOR.get(ev.get("category"), "#9aa0a6")
        cat_label = (ev.get("category") or "").upper()
        title = _fit(ev.get("headline") or ev["title"], 46)
        card_h = slot_h - 14
        parts.append(f'<rect x="{MARGIN_X}" y="{top}" width="{AD_W - 2 * MARGIN_X}" height="{card_h}" '
                    f'rx="18" fill="#152a3a" fill-opacity="0.65" stroke="#274155" stroke-width="1.5"/>')
        parts.append(f'<rect x="{MARGIN_X}" y="{top}" width="8" height="{card_h}" rx="4" fill="{color}"/>')
        parts.append(f'<text x="{MARGIN_X + 34}" y="{top + 40}" fill="{color}" font-size="22" '
                    f'font-weight="bold" letter-spacing="2">{_esc(cat_label)}</text>')
        parts.append(f'<text x="{MARGIN_X + 34}" y="{top + 78}" fill="#eef2f4" font-size="30">'
                    f'{_esc(title)}</text>')

    parts.append(f'''
    <rect x="0" y="{AD_H - AD_FOOTER_H}" width="{AD_W}" height="{AD_FOOTER_H}" fill="#0a1420"/>
    <text x="{AD_W / 2}" y="{AD_H - AD_FOOTER_H / 2 + 16}" fill="#e0a83a" font-size="46"
          font-weight="bold" text-anchor="middle">t.me/niche_kld</text>
    </svg>''')
    return "".join(parts)


def generate_ad() -> bytes:
    """Fixed-size (4:5) teaser card for use as ad creative: a diverse SAMPLE of
    categories (not the exhaustive week) so a cold viewer gets the pitch in
    2 seconds — breadth of niches, not a wall of text to read."""
    import db
    from config import DIGEST_DAYS
    rows = db.upcoming(days=DIGEST_DAYS)
    svg = build_ad_svg(rows)
    return cairosvg.svg2png(bytestring=svg.encode("utf-8"), output_width=AD_W)


def generate(days: int | None = None) -> bytes:
    """Return PNG bytes for the current week-ahead board. Height auto-fits the
    full week's content — never truncates."""
    import db
    from config import DIGEST_DAYS
    board_days = set(render.digest_days()[:days])
    rows = [row for row in db.upcoming(limit=500, days=DIGEST_DAYS) if row["date"] in board_days]
    svg = build_svg(rows)
    return cairosvg.svg2png(bytestring=svg.encode("utf-8"), output_width=W)


def telegram_photo() -> BytesIO:
    """Give Telegram a named photo within its size and aspect limits."""
    from PIL import Image

    with Image.open(BytesIO(generate())) as image:
        image.thumbnail((W, 5200))
        if image.height > image.width * 19:
            canvas = Image.new("RGB", ((image.height + 18) // 19, image.height), "white")
            canvas.paste(image, ((canvas.width - image.width) // 2, 0))
            image = canvas
        photo = BytesIO()
        image.convert("RGB").save(photo, format="JPEG", quality=90)
    photo.name = "afisha-week.jpg"
    photo.seek(0)
    return photo
