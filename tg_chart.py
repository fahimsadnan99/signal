"""
Result chart for the Telegram channel (user, 2026-12-23): after a WIN / LOSS, a small chart of the
last few 1-minute candles with an arrow on the trade candle, so people see which candle it was.

Needs Pillow (python3-pil, or `pip install pillow` in the venv). Without it, render() returns None
and the channel just gets the WIN / LOSS sticker as before.
"""

import io
import os
import time
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:          # no Pillow on this machine: charts are skipped
    Image = None

HERE = Path(__file__).parent
FLAGS = HERE / "tg_cards" / "flags"
LOGO = HERE / "public" / "logo.png"
BD_OFFSET = 6 * 3600
BEFORE = 4                    # candles shown before the trade candle (user: 3-6 candles in all)
S = 2                         # drawn at 2x, then scaled down (smooth edges)
W, H = 1200, 675

GREEN, RED = (34, 230, 87), (255, 59, 59)
FONT_FILES = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "C:/Windows/Fonts/arialbd.ttf",
              "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"]
BIG_FILES = ["C:/Windows/Fonts/impact.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
             "C:/Windows/Fonts/arialbd.ttf"]

available = Image is not None


def _font(size, big=False):
    for f in (BIG_FILES if big else FONT_FILES):
        if os.path.exists(f):
            return ImageFont.truetype(f, size * S)
    return ImageFont.load_default(size * S)


def _hm(ts):
    return time.strftime("%H:%M", time.gmtime(ts + BD_OFFSET))


def candles_for(t, rows):
    """Candles to draw: BEFORE candles, the trade candle and (after a first loss) the MTG candle.
    rows = {minute: [o, h, l, c]} from the price feed. The trade candles use the exact prices the
    result was decided with (entryPrice, r1Price, r2Price), so the chart always matches the result."""
    e = t["entryTime"]
    mtg = t.get("r1") == "loss" and t.get("r2Price") is not None
    minutes = [e - 60 * k for k in range(BEFORE, 0, -1)] + [e] + ([e + 60] if mtg else [])
    before = [m for m in rows if m < minutes[0]]
    prev = rows[max(before)][3] if before else None
    fixed = {e - 60: (None, t.get("entryPrice")), e: (t.get("entryPrice"), t.get("r1Price"))}
    if mtg:
        fixed[e + 60] = (t.get("r1Price"), t.get("r2Price"))
    out = []
    for m in minutes:
        r = rows.get(m)
        if r:
            o, h, l, c = r
            if h == l and prev is not None:      # one tick a minute (Yahoo, some pairs): body from the last close
                o, h, l = prev, max(prev, c), min(prev, c)
        elif prev is not None:
            o = h = l = c = prev
        else:
            o = h = l = c = None
        fo, fc = fixed.get(m, (None, None))
        if fo is not None:
            o = fo
        if fc is not None:
            c = fc
        if o is None or c is None:
            continue
        h = max(h if h is not None else o, o, c)
        l = min(l if l is not None else o, o, c)
        out.append({"t": m, "o": o, "h": h, "l": l, "c": c})
        prev = c
    return out


def _rr(d, box, r, **kw):
    d.rounded_rectangle([v * S for v in box], radius=r * S, **kw)


def _text(d, xy, text, font, fill, anchor="la", stroke=0, stroke_fill=(0, 0, 0)):
    d.text((xy[0] * S, xy[1] * S), text, font=font, fill=fill, anchor=anchor,
           stroke_width=stroke * S, stroke_fill=stroke_fill)


def _paste(img, path, size, xy):
    try:
        im = Image.open(path).convert("RGBA")
    except Exception:
        return
    if path == LOGO:
        im = im.crop(im.getbbox())
    im.thumbnail((size[0] * S, size[1] * S), Image.LANCZOS)
    img.paste(im, (int(xy[0] * S), int(xy[1] * S)), im)


def render(t, final, rows):
    """PNG bytes of the result chart, or None (no Pillow, or too little price data)."""
    if not available:
        return None
    cs = candles_for(t, rows)
    e = t["entryTime"]
    if len(cs) < 3 or not any(c["t"] == e for c in cs):
        return None
    up = t["dir"] == "up"
    win = final in ("win", "mtgWin")
    loss = final == "mtgLoss"
    res_col = GREEN if win else RED if loss else (170, 180, 190)
    dir_col = GREEN if up else RED

    img = Image.new("RGB", (W * S, H * S), (10, 16, 22))   # RGB base: the RGBA drawing below blends
    d = ImageDraw.Draw(img, "RGBA")   # RGBA mode: see-through colours blend instead of replacing
    for i in range(20):              # soft glow from the top-left in the result colour
        d.ellipse([(-500 + i * 30) * S, (-420 + i * 20) * S, (760 - i * 30) * S, (520 - i * 20) * S],
                  fill=res_col + (3,))

    # ---- header: round flags, pair, direction, result
    p = t["pair"][:-4] if t["pair"].endswith("_otc") else t["pair"]
    _paste(img, FLAGS / f"{p[3:6]}.png", (92, 92), (88, 26))
    _paste(img, FLAGS / f"{p[:3]}.png", (92, 92), (36, 26))
    name = f"{p[:3]}/{p[3:6]}" if len(p) == 6 else p
    fbig = _font(64, True)
    _text(d, (200, 72), name, fbig, (255, 255, 255), "lm", 2)
    bx = 200 + d.textlength(name, font=fbig) / S + 22
    label = "UP · CALL" if up else "DOWN · PUT"
    f = _font(26)
    bw = d.textlength(label, font=f) / S + 70
    _rr(d, (bx, 48, bx + bw, 96), 24, fill=dir_col, outline=(255, 255, 255), width=3 * S)
    _arrow(d, bx + 26, 72, up, 12, (255, 255, 255))
    _text(d, (bx + 44, 72), label, f, (255, 255, 255), "lm")
    word = "WIN" if win else "LOSS" if loss else "DRAW"
    if final in ("mtgWin", "mtgDraw"):
        word += " · MTG"
    f = _font(44, True)
    rw = d.textlength(word, font=f) / S + 56
    _rr(d, (W - 36 - rw, 40, W - 36, 104), 18, fill=res_col, outline=(255, 255, 255), width=3 * S)
    _text(d, (W - 36 - rw / 2, 72), word, f, (255, 255, 255), "mm", 2)

    # ---- chart
    x0, x1, y0, y1 = 70, W - 190, 160, 560
    lo, hi = min(c["l"] for c in cs), max(c["h"] for c in cs)
    span = (hi - lo) or abs(hi) * 0.0002 or 1
    lo, hi = lo - span * 0.32, hi + span * 0.32
    room, ph = 112, y1 - y0       # pixels kept free above / below the trade candles for the arrow
    for c in cs:
        if c["t"] in (e, e + 60):
            if up:   # arrow under the candle: its low must sit `room` px above the bottom
                lo = min(lo, (c["l"] * ph - room * hi) / (ph - room))
            else:    # arrow over the candle: its high must sit `room` px below the top
                hi = max(hi, lo + (c["h"] - lo) * ph / (ph - room))
    Y = lambda v: y1 - (v - lo) / (hi - lo) * (y1 - y0)
    for k in range(5):     # faint grid
        gy = y0 + (y1 - y0) * k / 4
        d.line([x0 * S, gy * S, (W - 40) * S, gy * S], fill=(255, 255, 255, 18), width=S)
    slot = (x1 - x0) / len(cs)
    cw = min(70, slot * 0.46)
    entry = t.get("entryPrice")
    if entry is not None:  # dashed entry line + its price on the right
        ey = Y(entry)
        xx = x0
        while xx < x1:
            d.line([xx * S, ey * S, min(xx + 14, x1) * S, ey * S], fill=(255, 210, 60, 230), width=2 * S)
            xx += 24
        _rr(d, (W - 186, ey - 18, W - 36, ey + 18), 9, fill=(255, 200, 40))
        _text(d, (W - 111, ey), _price(entry), _font(19), (40, 26, 0), "mm")
        _text(d, (W - 111, ey - 32), "ENTRY", _font(16), (255, 210, 60), "mm")
    f_time = _font(18)
    for i, c in enumerate(cs):
        cx = x0 + slot * (i + 0.5)
        col = GREEN if c["c"] > c["o"] else RED if c["c"] < c["o"] else (200, 200, 200)
        trade, mtgc = c["t"] == e, c["t"] == e + 60
        if trade or mtgc:  # glow box + WIN / LOSS tag on the trade (and MTG) candle
            same = c["c"] == c["o"]
            ok = not same and (c["c"] > c["o"]) == up
            gcol = (200, 200, 200) if same else GREEN if ok else RED
            _rr(d, (cx - slot * 0.42, y0 - 6, cx + slot * 0.42, y1 + 8), 18,
                fill=gcol + (38,), outline=gcol + (230,), width=3 * S)
            tag = ("MTG " if mtgc else "") + ("DRAW" if same else "WIN" if ok else "LOSS")
            ft = _font(22)
            tw = d.textlength(tag, font=ft) / S + 26
            _rr(d, (cx - tw / 2, y0 - 22, cx + tw / 2, y0 + 12), 10, fill=gcol)
            _text(d, (cx, y0 - 5), tag, ft, (255, 255, 255), "mm")
        d.line([cx * S, Y(c["h"]) * S, cx * S, Y(c["l"]) * S], fill=col, width=3 * S)
        top, bot = Y(max(c["o"], c["c"])), Y(min(c["o"], c["c"]))
        if bot - top < 3:
            top, bot = (top + bot) / 2 - 1.5, (top + bot) / 2 + 1.5
        _rr(d, (cx - cw / 2, top, cx + cw / 2, bot), 4, fill=col)
        _text(d, (cx, y1 + 30), _hm(c["t"]), f_time, (255, 255, 255) if trade or mtgc else (150, 165, 180), "mm")
        if trade or mtgc:  # user: show the trade candle (and the MTG candle) with an arrow
            _big_arrow(d, cx, Y(c["l"]) + 14 if up else Y(c["h"]) - 14, up, dir_col)

    # ---- footer
    f = _font(26)
    _text(d, (40, H - 40), "@TraderSadnan", f, (255, 255, 255), "lm")
    _text(d, (40 + d.textlength("@TraderSadnan", font=f) / S + 16, H - 40),
          "·  1 MINUTE  ·  " + _hm(e) + " BD", _font(22), (255, 210, 60), "lm")
    _paste(img, LOGO, (150, 84), (W - 186, H - 96))

    out = img.resize((W, H), Image.LANCZOS).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _price(v):
    return f"{v:.3f}" if v >= 20 else f"{v:.5f}"


def _arrow(d, x, y, up, s, col):
    pts = [(x, y - s), (x + s, y + s * 0.2), (x - s, y + s * 0.2)] if up else \
          [(x, y + s), (x + s, y - s * 0.2), (x - s, y - s * 0.2)]
    d.polygon([(a * S, b * S) for a, b in pts], fill=col)


def _big_arrow(d, x, tip, up, col):
    """Thick arrow with a white outline; its tip at `tip`, under the candle pointing up or over it pointing down."""
    g = 1 if up else -1
    head, shaft, hw, sw = 34, 40, 30, 12
    pts = [(x, tip), (x + hw, tip + g * head), (x + sw, tip + g * head), (x + sw, tip + g * (head + shaft)),
           (x - sw, tip + g * (head + shaft)), (x - sw, tip + g * head), (x - hw, tip + g * head)]
    d.polygon([(a * S, b * S) for a, b in pts], fill=col, outline=(255, 255, 255), width=3 * S)


DIGITS = HERE / "tg_cards" / "digits"
TIME_X, TIME_CY = 395, 50     # where the entry time goes in the card's top bar (pixels, 1200 x 555 card)


def card_with_time(path, hhmm):
    """The signal card with its entry time (e.g. 17:24) written in the top bar (user, 2026-12-23).
    The digits are pictures rendered in the card's own font. JPEG bytes, or None without Pillow."""
    if not available:
        return None
    try:
        img = Image.open(path).convert("RGB")
        x = TIME_X
        for ch in hhmm:
            g = Image.open(DIGITS / f"{'colon' if ch == ':' else ch}.png").convert("RGBA")
            img.paste(g, (x, TIME_CY - g.height * 64 // 120), g)   # glyph centre sits at 64/120 of its cell
            x += g.width + (6 if ch != ":" else 4)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=90)
        return buf.getvalue()
    except Exception:
        return None
