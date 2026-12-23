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
TIME_X, TIME_CY = 440, 58     # where the entry time goes in the card's top bar (pixels, 1200 x 675 card)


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
            img.paste(g, (x, TIME_CY - g.height // 2), g)   # all glyphs share one height: centred on the bar
            x += g.width + (6 if ch != ":" else 4)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=82)   # ~100 KB: quicker upload, looks the same
        return buf.getvalue()
    except Exception:
        return None


RESULT_LABEL = {"win": ("WIN", GREEN), "mtgWin": ("WIN · MTG", GREEN), "mtgLoss": ("LOSS", RED),
                "draw": ("DRAW", (170, 180, 190)), "mtgDraw": ("DRAW · MTG", (170, 180, 190))}


PAGE_ROWS = 15   # trades per picture; more go on the next picture of the album


def render_daily(day_label, trades):
    """Daily report pictures (user, 2026-12-23): one column, one trade under the other (readable on a
    phone), PAGE_ROWS trades a picture. Page 1 starts with win % / loss % and the counts.
    trades = [{"t": entry unix, "pair", "dir", "final"}]. Returns a list of PNG bytes ([] without Pillow)."""
    if not available:
        return []
    trades = sorted((x for x in trades if x["final"] in RESULT_LABEL), key=lambda z: z["t"])
    pages = [trades[i:i + PAGE_ROWS] for i in range(0, len(trades), PAGE_ROWS)] or [[]]
    return [_daily_page(day_label, trades, rows, n, len(pages)) for n, rows in enumerate(pages, 1)]


def _daily_page(day_label, trades, rows, page, pages):
    Wd, row_h = 900, 66
    wins = sum(1 for x in trades if x["final"] in ("win", "mtgWin"))
    w1 = sum(1 for x in trades if x["final"] == "win")
    losses = sum(1 for x in trades if x["final"] == "mtgLoss")
    draws = len(trades) - wins - losses
    decided = wins + losses
    wp = round(100 * wins / decided) if decided else 0
    top = 430 if page == 1 else 150
    Hh = top + len(rows) * row_h + 100
    img = Image.new("RGB", (Wd * S, Hh * S), (10, 16, 22))
    d = ImageDraw.Draw(img, "RGBA")
    for i in range(20):
        d.ellipse([(-500 + i * 30) * S, (-420 + i * 20) * S, (760 - i * 30) * S, (520 - i * 20) * S], fill=GREEN + (3,))

    if page == 1:
        _text(d, (36, 58), "DAILY REPORT", _font(60, True), (255, 255, 255), "lm", 2)
        _text(d, (38, 110), day_label, _font(24), (255, 210, 60), "lm")
        _paste(img, LOGO, (160, 96), (Wd - 196, 12))
        cx, cy, r = 128, 268, 82                                    # win-rate ring
        box = [(cx - r) * S, (cy - r) * S, (cx + r) * S, (cy + r) * S]
        d.arc(box, 0, 360, fill=RED if decided else (60, 70, 80), width=18 * S)
        if wins:
            d.arc(box, -90, -90 + 360 * wins / decided, fill=GREEN, width=18 * S)
        _text(d, (cx, cy - 8), f"{wp}%", _font(46, True), (255, 255, 255), "mm")
        _text(d, (cx, cy + 30), "WIN RATE", _font(15), (170, 185, 200), "mm")
        grey = (170, 180, 190)
        stats = [("SIGNALS", str(len(trades)), (255, 255, 255)), ("WIN", str(wins), GREEN), ("LOSS", str(losses), RED),
                 ("DRAW", str(draws), grey), ("MTG WIN", str(wins - w1), GREEN),
                 ("LOSS RATE", f"{100 - wp if decided else 0}%", RED)]
        for k, (name, val, col) in enumerate(stats):
            bx, by = 250 + (k % 3) * 210, 160 + (k // 3) * 114
            _rr(d, (bx, by, bx + 196, by + 102), 16, fill=(255, 255, 255, 14), outline=col + (200,), width=2 * S)
            _text(d, (bx + 98, by + 42), val, _font(46, True), col, "mm")
            _text(d, (bx + 98, by + 84), name, _font(17), (200, 210, 220), "mm")
        if decided:                                                 # win / loss bar
            bx0, bx1, by = 36, Wd - 36, 392
            _rr(d, (bx0, by, bx1, by + 10), 5, fill=RED)
            if wins:
                _rr(d, (bx0, by, bx0 + (bx1 - bx0) * wins / decided, by + 10), 5, fill=GREEN)
    else:
        _text(d, (36, 52), "DAILY REPORT", _font(42, True), (255, 255, 255), "lm", 2)
        _text(d, (38, 96), day_label, _font(22), (255, 210, 60), "lm")
        _text(d, (Wd - 36, 60), f"{page} / {pages}", _font(28), (170, 185, 200), "rm")

    f_t, f_p, f_r = _font(26), _font(28), _font(22)
    for k, x in enumerate(rows):                                   # one trade a row
        y = top + k * row_h
        _rr(d, (36, y, Wd - 36, y + row_h - 10), 12, fill=(255, 255, 255, 12 if k % 2 else 22))
        ym = y + (row_h - 10) / 2
        _text(d, (56, ym), _hm(x["t"]), f_t, (255, 210, 60), "lm")
        p = x["pair"][:-4] if x["pair"].endswith("_otc") else x["pair"]
        _paste(img, FLAGS / f"{p[3:6]}.png", (36, 36), (166, ym - 18))
        _paste(img, FLAGS / f"{p[:3]}.png", (36, 36), (146, ym - 18))
        _text(d, (216, ym), f"{p[:3]}/{p[3:6]}", f_p, (255, 255, 255), "lm")
        up = x["dir"] == "up"
        _arrow(d, 400, ym, up, 10, GREEN if up else RED)
        _text(d, (418, ym), "UP" if up else "DOWN", f_r, GREEN if up else RED, "lm")
        label, col = RESULT_LABEL[x["final"]]
        lw = d.textlength(label, font=f_r) / S + 30
        _rr(d, (Wd - 56 - lw, ym - 19, Wd - 56, ym + 19), 10, fill=col)
        _text(d, (Wd - 56 - lw / 2, ym), label, f_r, (255, 255, 255), "mm")

    f = _font(24)
    _text(d, (36, Hh - 46), "@TraderSadnan", f, (255, 255, 255), "lm")
    _text(d, (36 + d.textlength("@TraderSadnan", font=f) / S + 14, Hh - 46), "·  1 MINUTE SIGNALS  ·  BD TIME",
          _font(20), (255, 210, 60), "lm")
    out = img.resize((Wd, Hh), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue()


NOTICE_THEME = {"off": (RED, (90, 14, 20)), "holiday": ((168, 85, 247), (52, 18, 80)), "news": ((255, 196, 0), (80, 58, 0)),
                "closed": ((56, 189, 248), (8, 40, 70)), "hours": (GREEN, (6, 60, 24))}


def render_notice(kind, title, sub, lines, big=None, big_size=110):
    """Notice picture for the channel (user, 2026-12-23): market closed (Sat/Sun), bank holiday, or a red
    news warning. English only on the picture (the Bangla text goes in the caption). PNG bytes or None."""
    if not available:
        return None
    col, deep = NOTICE_THEME[kind]
    img = Image.new("RGB", (W * S, H * S), (10, 16, 22))
    d = ImageDraw.Draw(img, "RGBA")
    for i in range(22):
        d.ellipse([(-520 + i * 26) * S, (-300 + i * 18) * S, (700 - i * 26) * S, (900 - i * 18) * S], fill=col + (4,))
    d.rectangle([0, 0, W * S, 10 * S], fill=col)
    d.rectangle([0, (H - 10) * S, W * S, H * S], fill=col)

    cx, cy = 230, 330                                   # icon
    if kind == "news":
        tri = [(cx, cy - 150), (cx + 165, cy + 120), (cx - 165, cy + 120)]
        d.polygon([(a * S, b * S) for a, b in tri], fill=col, outline=(255, 255, 255), width=8 * S)
        _rr(d, (cx - 16, cy - 70, cx + 16, cy + 40), 12, fill=(30, 20, 0))
        d.ellipse([(cx - 19) * S, (cy + 58) * S, (cx + 19) * S, (cy + 96) * S], fill=(30, 20, 0))
    elif kind == "hours":                               # clock showing 2:00
        d.ellipse([(cx - 155) * S, (cy - 155) * S, (cx + 155) * S, (cy + 155) * S], fill=(245, 245, 250), outline=col, width=16 * S)
        import math
        for k in range(12):
            a = math.radians(k * 30)
            r1, r2 = (112, 132) if k % 3 else (100, 132)
            d.line([(cx + r1 * math.sin(a)) * S, (cy - r1 * math.cos(a)) * S, (cx + r2 * math.sin(a)) * S,
                    (cy - r2 * math.cos(a)) * S], fill=(40, 48, 58), width=(8 if k % 3 == 0 else 4) * S)
        d.line([cx * S, cy * S, (cx + 70 * math.sin(math.radians(60))) * S, (cy - 70 * math.cos(math.radians(60))) * S],
               fill=(20, 26, 34), width=14 * S)
        d.line([cx * S, cy * S, cx * S, (cy - 108) * S], fill=(20, 26, 34), width=9 * S)
        d.ellipse([(cx - 14) * S, (cy - 14) * S, (cx + 14) * S, (cy + 14) * S], fill=col)
    elif kind == "closed":                              # crescent moon + stars: the day's session is over
        mask = Image.new("L", img.size, 0)               # crescent = big circle minus an offset circle
        md = ImageDraw.Draw(mask)
        md.ellipse([(cx - 150) * S, (cy - 150) * S, (cx + 150) * S, (cy + 150) * S], fill=255)
        md.ellipse([(cx - 80) * S, (cy - 205) * S, (cx + 200) * S, (cy + 75) * S], fill=0)
        img.paste((255, 214, 90), (0, 0), mask)
        for sx, sy, r in ((cx + 150, cy + 110, 18), (cx + 95, cy + 170, 11), (cx + 185, cy + 20, 10)):
            d.polygon([((sx + r * dx) * S, (sy + r * dy) * S) for dx, dy in
                       ((0, -1), (.3, -.3), (1, 0), (.3, .3), (0, 1), (-.3, .3), (-1, 0), (-.3, -.3))], fill=(255, 255, 255))
    else:
        _rr(d, (cx - 150, cy - 130, cx + 150, cy + 150), 30, fill=(245, 245, 250), outline=(255, 255, 255), width=6 * S)
        _rr(d, (cx - 150, cy - 130, cx + 150, cy - 50), 30, fill=col)
        d.rectangle([(cx - 150) * S, (cy - 80) * S, (cx + 150) * S, (cy - 50) * S], fill=col)
        for k in (-80, 80):
            _rr(d, (cx + k - 12, cy - 160, cx + k + 12, cy - 100), 10, fill=(60, 66, 76))
        w = 22
        for a, b in (((cx - 70, cy - 10), (cx + 70, cy + 120)), ((cx + 70, cy - 10), (cx - 70, cy + 120))):
            d.line([a[0] * S, a[1] * S, b[0] * S, b[1] * S], fill=deep if kind == "holiday" else (200, 20, 30), width=w * S)

    x = 450
    _text(d, (x, 150), title, _font(92, True), (255, 255, 255), "lm", 3)
    _text(d, (x, 228), sub, _font(30), col, "lm")
    y = 300
    if big:
        _text(d, (x, y + 42), big, _font(big_size, True), col, "lm", 3)
        y += 40 + big_size * 0.82
    for ln in lines:
        f = _font(30)
        tw = d.textlength(ln, font=f) / S + 40
        _rr(d, (x, y, x + tw, y + 56), 14, fill=(255, 255, 255, 18), outline=col + (160,), width=2 * S)
        _text(d, (x + 20, y + 28), ln, f, (255, 255, 255), "lm")
        y += 72
    f = _font(26)
    _text(d, (40, H - 44), "@TraderSadnan", f, (255, 255, 255), "lm")
    _text(d, (40 + d.textlength("@TraderSadnan", font=f) / S + 16, H - 44), "·  1 MINUTE SIGNALS  ·  BD TIME",
          _font(22), (255, 210, 60), "lm")
    _paste(img, LOGO, (150, 84), (W - 186, H - 106))
    out = img.resize((W, H), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _flag(img, cur, size, xy):
    """Round currency flag (tg_cards/flags/USD.png ...) at xy (top-left), size px."""
    _paste(img, FLAGS / f"{cur}.png", (size, size), xy)


def render_news_signal(hhmm, items, pairs):
    """News signal picture (user, 2026-12-23), posted 5 minutes before a red news: the news, its time in
    Bangladesh, and a plain UP / DOWN for each pair. English only (Bangla goes in the caption).
    items = [{"cur", "title", "forecast", "previous"}], pairs = [["EURUSD", "down"], ...]. PNG or None."""
    if not available or not pairs:
        return None
    gold = (255, 196, 0)
    img = Image.new("RGB", (W * S, H * S), (9, 14, 22))
    d = ImageDraw.Draw(img, "RGBA")
    for i in range(24):                                  # soft gold glow, top left
        d.ellipse([(-600 + i * 24) * S, (-420 + i * 16) * S, (520 - i * 24) * S, (560 - i * 16) * S], fill=gold + (3,))
    d.rectangle([0, 0, W * S, 8 * S], fill=gold)
    d.rectangle([0, (H - 8) * S, W * S, H * S], fill=gold)

    # head: title on the left, the news time (BD) in a box on the right
    _rr(d, (40, 34, 268, 76), 21, fill=gold)
    _text(d, (154, 55), "HIGH IMPACT NEWS", _font(20), (20, 14, 0), "mm")
    _text(d, (40, 132), "NEWS SIGNAL", _font(84, True), (255, 255, 255), "lm", 3)
    _rr(d, (880, 30, 1160, 168), 24, fill=(255, 255, 255, 14), outline=gold + (200,), width=3 * S)
    _text(d, (1020, 56), "NEWS TIME", _font(20), gold, "mm")
    _text(d, (1020, 108), hhmm, _font(70, True), (255, 255, 255), "mm", 2)
    _text(d, (1020, 150), "BANGLADESH TIME", _font(17), (200, 208, 224), "mm")

    # the news
    y = 196
    for n in items[:3]:
        _flag(img, n.get("cur", ""), 40, (40, y))
        title = f"{n.get('cur', '')}  ·  {n.get('title', '')}"
        f = _font(28)
        while d.textlength(title, font=f) / S > 700 and len(title) > 10:
            title = title[:-2]
        _text(d, (96, y + 20), title, f, (255, 255, 255), "lm")
        fc, pv = n.get("forecast"), n.get("previous")
        if fc or pv:
            _text(d, (1160, y + 20), f"F {fc or '-'}   P {pv or '-'}", _font(22), (170, 180, 200), "rm")
        y += 52
    if len(items) > 3:
        _text(d, (96, y + 8), f"+{len(items) - 3} MORE", _font(20), (170, 180, 200), "lm")

    # the pairs: two per row
    pairs = pairs[:4]                                   # 3 at most from news_view; the 3rd sits centred
    top = 356 if len(pairs) > 2 else 400
    cw, ch, gap = 548, 104, 24
    for i, (p, way) in enumerate(pairs):
        x0 = 40 + (i % 2) * (cw + gap) if len(pairs) > 1 and not (i == 2 and len(pairs) == 3) else (W - cw) / 2
        y0 = top + (i // 2) * (ch + 14)
        up = way == "up"
        col = GREEN if up else RED
        _rr(d, (x0, y0, x0 + cw, y0 + ch), 26, fill=col + (26,), outline=col + (190,), width=3 * S)
        _flag(img, p[:3], 56, (x0 + 22, y0 + 28))
        _flag(img, p[3:6], 56, (x0 + 58, y0 + 28))
        _text(d, (x0 + 132, y0 + ch / 2), f"{p[:3]}/{p[3:6]}", _font(46, True), (255, 255, 255), "lm", 2)
        bx = x0 + cw - 206
        _rr(d, (bx, y0 + 18, x0 + cw - 18, y0 + ch - 18), 20, fill=col)
        _arrow(d, bx + 40, y0 + ch / 2 + (6 if up else -6), up, 20, (255, 255, 255))
        _text(d, (bx + 68, y0 + ch / 2), "UP" if up else "DOWN", _font(44, True), (255, 255, 255), "lm")

    f = _font(26)
    _text(d, (40, H - 44), "@TraderSadnan", f, (255, 255, 255), "lm")
    _text(d, (40 + d.textlength("@TraderSadnan", font=f) / S + 16, H - 44), "·  NEWS SIGNAL  ·  BD TIME",
          _font(22), gold, "lm")
    _paste(img, LOGO, (110, 62), (W - 150, H - 76))
    out = img.resize((W, H), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue()
