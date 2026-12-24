"""
Send each locked signal (and its result) to a Telegram channel or group.

Off unless both are set (in /etc/signal.env on the VPS):
  TELEGRAM_BOT_TOKEN=123456:ABC...      from @BotFather
  TELEGRAM_CHAT_ID=-100...              private channel: its numeric id (find it with: python3 tg_notify.py find)
                                        public channel: @username also works
Optional:
  TELEGRAM_ONLY_SUPER=1                 send only SUPER signals
  TELEGRAM_RESULTS=0                    do not send the results (WIN / LOSS)
  TELEGRAM_STICKER_UP=<file_id>         sticker posted when an UP trade starts (:00)  (get the id with:
  TELEGRAM_STICKER_DOWN=<file_id>       sticker posted when a DOWN trade starts      python3 tg_notify.py stickers)
  TELEGRAM_STICKER_SUPER_UP=<file_id>   fiery sticker for SUPER signals (falls back to the UP / DOWN sticker)
  TELEGRAM_STICKER_SUPER_DOWN=<file_id>
  TELEGRAM_STICKER_WIN=<file_id>        sticker with every WIN (first trade or MTG)
  TELEGRAM_STICKER_LOSS=<file_id>       sticker with every LOSS (MTG lost too)
  TELEGRAM_STICKER_MTG=<file_id>        sticker posted when the first trade loses (take the MTG, same side)
  TELEGRAM_CARDS=0                      signal as plain text, without the picture card (tg_cards/PAIR-dir-super.jpg)
  TELEGRAM_CHARTS=0                     no result chart (the last candles, arrow on the trade candle) with WIN / LOSS

The bot must be an admin of the channel (with "Post messages").
Messages go out on a background thread, so a slow Telegram never delays the signals.

  python3 tg_notify.py find    -> lists the chats the bot has seen (post anything in the channel first)
  python3 tg_notify.py stickers -> send your stickers to the bot (or post them in the channel), this prints their ids
  python3 tg_notify.py test    -> sends a test message (and the stickers) to TELEGRAM_CHAT_ID
  python3 tg_notify.py pin     -> posts the signal-hours picture again and pins it (also done once by itself)
"""

import http.client
import json
import os
import queue
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

import clock      # same corrected clock the server locks signals with
import tg_chart   # result chart picture (needs Pillow; skipped without it)
import news_view  # news signal: which way the pairs go, 5 min before red news

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
ONLY_SUPER = os.environ.get("TELEGRAM_ONLY_SUPER", "0").strip() == "1"
RESULTS = os.environ.get("TELEGRAM_RESULTS", "1").strip() != "0"
STICKER = {"up": os.environ.get("TELEGRAM_STICKER_UP", "").strip(),
           "down": os.environ.get("TELEGRAM_STICKER_DOWN", "").strip(),
           "mtg": os.environ.get("TELEGRAM_STICKER_MTG", "").strip(),
           "superup": os.environ.get("TELEGRAM_STICKER_SUPER_UP", "").strip(),
           "superdown": os.environ.get("TELEGRAM_STICKER_SUPER_DOWN", "").strip(),
           "win": os.environ.get("TELEGRAM_STICKER_WIN", "").strip(),
           "loss": os.environ.get("TELEGRAM_STICKER_LOSS", "").strip()}
BD_OFFSET = 6 * 3600
REPLY = os.environ.get("TELEGRAM_REPLY", "0").strip() == "1"   # user: MTG / result as plain posts, not replies quoting the signal
CARDS = os.environ.get("TELEGRAM_CARDS", "1").strip() != "0"    # user: signal as a picture card, text as its caption
CHARTS = os.environ.get("TELEGRAM_CHARTS", "1").strip() != "0"  # user: chart with the WIN / LOSS
CARD_DIR = Path(__file__).parent / "tg_cards"
CARD_IDS = Path(__file__).parent / "data" / "tg_cards.json"     # card file -> Telegram file_id (upload each card once)
rows_for = None   # set by server.py: pair -> {minute: [o, h, l, c]} (1-minute candles for the result chart)
TG_FROM, TG_TO = 14 * 60, 23 * 60 + 30   # user: channel signals 2:00 PM - 11:30 PM Bangladesh time (the site keeps its own hours)
NEWS_GAP = 15 * 60       # user: no channel signal from 15 min before to 15 min after red news
NEWS_WARN = 30 * 60      # the news warning goes out this long before the news
NOTICE_AT = 13 * 60 + 30 # market closed / bank holiday picture at 1:30 PM (before signals would start)
NOTICES = os.environ.get("TELEGRAM_NOTICES", "1").strip() != "0"
DAILY = os.environ.get("TELEGRAM_DAILY", "1").strip() != "0"
POSTED = Path(__file__).parent / "data" / "tg_posted.json"   # notices / reports already sent (survives a restart)
STICKER_LEAD = 0.4   # seconds: the entry sticker is sent this much before the minute starts, so it lands on :00

enabled = bool(TOKEN and CHAT)
status = {"enabled": enabled, "sent": 0, "error": None}

_q = queue.Queue()
_msg_id = {}      # trade id -> Telegram message id (a result replies to its signal)
_done = set()     # trade ids whose result was already sent
_mtg = set()      # trade ids whose MTG call was already sent
_sent = set()     # trade ids whose signal went out from this run (MTG + result only follow these)
_minutes = set()  # entry minutes that already have a signal in the channel (user: one signal at a time)
_worker = None
_worker_lock = threading.Lock()

LOGIC = {"mtf": "লজিক ১", "bb1": "লজিক ২", "bb2": "লজিক ৩", "bb3": "লজিক ৪"}


def _hide(text):
    return str(text).replace(TOKEN, "***") if TOKEN else str(text)


def _pair(p):
    otc = p.endswith("_otc")
    p = p[:-4] if otc else p
    name = f"{p[:3]}/{p[3:]}" if len(p) == 6 else p
    return name + (" (OTC)" if otc else "")


FLAG = {"EUR": "🇪🇺", "USD": "🇺🇸", "GBP": "🇬🇧", "JPY": "🇯🇵", "AUD": "🇦🇺", "CAD": "🇨🇦", "CHF": "🇨🇭",
        "NZD": "🇳🇿", "SGD": "🇸🇬", "HKD": "🇭🇰", "CNY": "🇨🇳", "INR": "🇮🇳", "TRY": "🇹🇷", "ZAR": "🇿🇦",
        "MXN": "🇲🇽", "BRL": "🇧🇷", "NOK": "🇳🇴", "SEK": "🇸🇪", "DKK": "🇩🇰", "PLN": "🇵🇱", "BDT": "🇧🇩"}


def _flags(p):
    """Flags of the two currencies, e.g. AUDJPY -> 🇦🇺🇯🇵 (user); 💱 when one is unknown."""
    p = p[:-4] if p.endswith("_otc") else p
    a, b = FLAG.get(p[:3]), FLAG.get(p[3:6])
    return a + b if a and b and len(p) == 6 else "💱"


def _hm(ts):
    return time.strftime("%H:%M", time.gmtime(ts + BD_OFFSET))


def _logics(t):
    keys = (t.get("checks") or {}).get("logics") or [t.get("kind")]
    return ", ".join(LOGIC[k] for k in keys if k in LOGIC)


LINE = "━━━━━━━━━━━━━━━━"


def _signal_text(t, caption=False):
    """Signal post (user, 2026-12-23): divider lines, big coloured direction, flags + bold pair,
    bold entry time, strength as stars instead of logic names, @TraderSadnan at the end.
    caption=True: under the picture card, which already shows the pair and direction, so the
    NEW SIGNAL / pair / UP-DOWN lines are left out (user)."""
    up = t["dir"] == "up"
    head = "🔥🔥 <b>SUPER SIGNAL</b> 🔥🔥" if t.get("super") else "🔔 <b>NEW SIGNAL</b> 🔔"
    arrow = "🟢🟢 <b>UP ⬆️ CALL</b>" if up else "🔴🔴 <b>DOWN ⬇️ PUT</b>"
    stars = max(1, min(5, int(t.get("stars") or 0)))
    top = "" if caption else (f"{head}\n{LINE}\n"
                              f"{_flags(t['pair'])} <b>{_pair(t['pair'])}</b>\n"
                              f"{arrow}\n{LINE}\n")
    return (top +
            f"⏰ এন্ট্রি: <b>{_hm(t['entryTime'])}</b> 🇧🇩\n"
            f"⌛ মেয়াদ: <b>১ মিনিট</b>\n"
            f"🔁 MTG: <b>১ ধাপ, একই দিকে</b>\n"
            f"💪 শক্তি: {'⭐' * stars}\n"
            f"⚠️ পেয়ারের রিটার্ন <b>৮০% বা বেশি</b> থাকলে তবেই নিন\n"   # user: take it only at 80%+ payout
            + ("⚠️ <b>Yahoo-র দামে সিগন্যাল</b> (Quotex-এর দাম ছিল না) — কম নির্ভরযোগ্য\n" if t.get("feed") == "yahoo" else "")
            + f"{LINE}\n"
            "📩 @TraderSadnan")   # user: their Telegram username, tap to message them


RESULT_TEXT = {
    "win": "✅ <b>WIN</b> — প্রথম ট্রেডেই জয়",
    "mtgWin": "✅ <b>WIN (MTG)</b> — MTG-তে জয়",
    "draw": "➖ <b>DRAW</b> — সমান সমান",
    "mtgDraw": "➖ <b>DRAW (MTG)</b>",
    "mtgLoss": "❌ <b>LOSS</b> — MTG-তেও হার",
}


_conn = None
_conn_lock = threading.Lock()


def _post(method, body, ctype, timeout=30):
    """POST to the Bot API over one kept-open HTTPS connection (no new TLS handshake for every message,
    user: signals as fast as possible). Reconnects once if the old connection was closed."""
    global _conn
    with _conn_lock:
        for attempt in (0, 1):
            try:
                if _conn is None:
                    _conn = http.client.HTTPSConnection("api.telegram.org", timeout=timeout)
                _conn.request("POST", f"/bot{TOKEN}/{method}", body=body,
                              headers={"Content-Type": ctype, "Connection": "keep-alive"})
                r = _conn.getresponse()
                data = r.read()
                if r.getheader("Connection", "").lower() == "close":
                    _conn.close()
                    _conn = None
                return json.loads(data.decode())   # Telegram explains errors in the body (wrong chat id, not admin...)
            except (http.client.HTTPException, OSError, ValueError):
                try:
                    _conn.close()
                except Exception:
                    pass
                _conn = None
                if attempt:
                    raise


def _api(method, params=None):
    return _post(method, urllib.parse.urlencode(params or {}).encode(), "application/x-www-form-urlencoded", 15)


def _api_file(method, params, field, name, data, more=()):
    """POST with uploaded files (multipart/form-data): (field, name, data), plus `more` such tuples."""
    b = uuid.uuid4().hex
    body = b""
    for k, v in params.items():
        body += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    for fld, nm, dat in ((field, name, data),) + tuple(more):
        body += (f'--{b}\r\nContent-Disposition: form-data; name="{fld}"; filename="{nm}"\r\n'
                 f"Content-Type: application/octet-stream\r\n\r\n").encode() + dat + b"\r\n"
    body += f"--{b}--\r\n".encode()
    return _post(method, body, f"multipart/form-data; boundary={b}")


def _card_ids():
    try:
        return json.loads(CARD_IDS.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def _photo(key, caption, path=None, data=None, name="chart.png"):
    """Send a picture with an HTML caption. A card file is uploaded once, then sent by its file_id.
    Returns True when it went out."""
    params = {"chat_id": CHAT, "parse_mode": "HTML"}
    if caption:
        params["caption"] = caption
    ids = _card_ids() if path else {}
    for attempt in range(3):
        try:
            if path and ids.get(path.name):
                res = _api("sendPhoto", dict(params, photo=ids[path.name]))
                if not res.get("ok"):          # file_id no longer valid: upload the file again
                    ids.pop(path.name, None)
                    continue
            else:
                res = _api_file("sendPhoto", params, "photo", path.name if path else name,
                                path.read_bytes() if path else data)
            if res.get("ok"):
                if key:
                    _msg_id[key] = res["result"]["message_id"]
                if path:
                    ids[path.name] = res["result"]["photo"][-1]["file_id"]
                    CARD_IDS.parent.mkdir(parents=True, exist_ok=True)
                    CARD_IDS.write_text(json.dumps(ids), encoding="utf-8")
                status["sent"] += 1
                status["error"] = None
                return True
            status["error"] = res.get("description", "unknown error")
            return False
        except Exception as exc:
            status["error"] = _hide(exc)
            time.sleep(2 + attempt * 3)
    return False


def _card_job(t):
    """Signal as its picture card with the text as caption (user); plain text if there is no card."""
    text, cap = _signal_text(t), _signal_text(t, caption=True)
    p = t["pair"][:-4] if t["pair"].endswith("_otc") else t["pair"]
    path = CARD_DIR / f"{p}-{t['dir']}-{1 if t.get('super') else 0}.jpg"
    if CARDS and path.exists():
        timed = tg_chart.card_with_time(path, _hm(t["entryTime"]))   # user: the entry time on the card
        if timed and _photo(t["id"], cap, data=timed, name="card.jpg"):
            # how early the card reached the channel (see it with: journalctl -u signal | grep telegram)
            print(f"telegram: {p} card posted {t['entryTime'] - clock.now():.1f} s before entry", flush=True)
            return
        if _photo(t["id"], cap, path=path):                          # no Pillow: the card without the time
            return
    _send(t["id"], text)


def _chart_job(t, final):
    """Result chart: the last candles with an arrow on the trade candle (user)."""
    try:
        rows = rows_for(t["pair"]) if rows_for else {}
        png = tg_chart.render(t, final, rows or {})
    except Exception as exc:
        status["error"] = _hide(exc)
        return
    if png:
        _photo(None, None, data=png)


def _send(key, text, reply_to=None, sticker=None):
    if sticker:
        method, params = "sendSticker", {"chat_id": CHAT, "sticker": sticker}
    else:
        method = "sendMessage"
        params = {"chat_id": CHAT, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}
    if reply_to:
        params["reply_to_message_id"] = reply_to
        params["allow_sending_without_reply"] = "true"
    for attempt in range(3):
        try:
            res = _api(method, params)
            if res.get("ok"):
                if key:
                    _msg_id[key] = res["result"]["message_id"]
                status["sent"] += 1
                status["error"] = None
            else:
                status["error"] = res.get("description", "unknown error")
            return
        except Exception as exc:   # network trouble: try again shortly
            status["error"] = _hide(exc)
            time.sleep(2 + attempt * 3)


def _run():
    while True:
        job = _q.get()
        try:
            if job[0] is _api:           # connection warm-up: its answer does not matter
                _api(*job[1:])
            elif callable(job[0]):
                job[0](*job[1:])
            else:
                _send(*job)
        except Exception as exc:
            status["error"] = _hide(exc)


def _push(*job):
    global _worker
    if not enabled:
        return
    with _worker_lock:
        if _worker is None:
            _worker = threading.Thread(target=_run, daemon=True)
            _worker.start()
    _q.put(job)


def _bd_min(ts):
    return int((ts + BD_OFFSET) % 86400 // 60)


def _bd_day(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts + BD_OFFSET))


_news = []   # red news near now (from the server's Forex Factory calendar, updated by tick())


def news_block(entry):
    """Is this entry minute too close to red news? (user: 15 min before to 15 min after; a trade can
    run 2 minutes with its MTG, so it must also end before the 15 minutes start)"""
    return any(n["t"] - NEWS_GAP - 120 < entry < n["t"] + NEWS_GAP for n in _news)


def wanted(t):
    e = t["entryTime"]
    return (enabled and (t.get("kind") == "ml" or t.get("super") or not ONLY_SUPER)
            and TG_FROM <= _bd_min(e) < TG_TO and not news_block(e))


_cand = {}        # entry minute -> [(rank, trade)] locked for it, waiting for the choice
DECIDE_AT = 57.6  # second of the minute when the choice is made at the latest (signals lock from :50 to :58)


def _rank(t, score):
    return (1 if t.get("super") else 0, score or 0, t.get("stars") or 0)   # SUPER is always priority 1


def signal(t, score=0):
    """Call once, right when a signal is locked. Only ONE signal per entry minute goes to the channel
    (user): a SUPER signal goes at once; otherwise the strongest of the minute is chosen after the last lock."""
    if not wanted(t) or t["entryTime"] in _minutes:
        return
    entry = t["entryTime"]
    first = entry not in _cand
    _cand.setdefault(entry, []).append((_rank(t, score), t))
    if t.get("super"):
        flush(entry)
    elif first:
        timer = threading.Timer(max(0.0, entry - 60 + DECIDE_AT - clock.now()), flush, args=(entry,))
        timer.daemon = True
        timer.start()


def flush(entry):
    """Send the strongest signal locked for this entry minute (once)."""
    with _worker_lock:
        if entry in _minutes or not _cand.get(entry):
            return
        _minutes.add(entry)
        t = max(_cand.pop(entry), key=lambda c: c[0])[1]
    for old in [m for m in _cand if m < entry - 600]:
        _cand.pop(old, None)
    _sent.add(t["id"])
    t["tg"] = True                       # saved with the trade: the daily report counts channel signals only
    _push(_card_job, t)                  # the signal (card + text) first, before the entry minute
    st = (t.get("super") and STICKER.get("super" + t["dir"])) or STICKER.get(t["dir"])
    if st:   # then the UP / DOWN sticker right when the entry minute starts (user: "enter now" cue)
        timer = threading.Timer(max(0.0, entry - clock.now() - STICKER_LEAD), _push, args=(None, None, None, st))
        timer.daemon = True
        timer.start()


def mtg(t):
    """Call when the first trade lost: the MTG (same side, next minute) starts now."""
    if t["id"] not in _sent or t["id"] in _mtg or time.time() - t.get("entryTime", 0) > 180:
        return
    _mtg.add(t["id"])
    if STICKER.get("mtg"):
        _push(None, None, (_msg_id.get(t["id"]) if REPLY else None), STICKER["mtg"])
    arrow = "🟢 <b>UP ⬆️</b>" if t["dir"] == "up" else "🔴 <b>DOWN ⬇️</b>"
    _push(None, f"🔁 <b>MTG নিন — এখনই</b>\n{LINE}\n{_flags(t['pair'])} <b>{_pair(t['pair'])}</b> · একই দিকে {arrow}\n"
                f"⌛ মেয়াদ: <b>১ মিনিট</b>",
          (_msg_id.get(t["id"]) if REPLY else None))


def result(t, final):
    """Call with the trade's final result; sends once, and only for signals locked in this run."""
    if not RESULTS or t["id"] not in _sent or t["id"] in _done or final not in RESULT_TEXT:
        return   # a signal locked before a restart gets no MTG / result message (its signal never went out)
    _done.add(t["id"])
    st = STICKER.get({"win": "win", "mtgWin": "win", "mtgLoss": "loss"}.get(final, ""))
    if st:   # user: the WIN / LOSS sticker says it all - no extra result text
        _push(None, None, (_msg_id.get(t["id"]) if REPLY else None), st)
    else:
        text = f"{RESULT_TEXT[final]}\n{_flags(t['pair'])} <b>{_pair(t['pair'])}</b> · {_hm(t['entryTime'])}"   # draw, or no sticker set
        _push(None, text, (_msg_id.get(t["id"]) if REPLY else None))
    if CHARTS and tg_chart.available:   # then the chart: which candle it was, with an arrow (user)
        _push(_chart_job, dict(t), final)   # a copy: the trade dict keeps changing


def _posted():
    try:
        return set(json.loads(POSTED.read_text(encoding="utf-8")))
    except (FileNotFoundError, ValueError):
        return set()


_done_keys = None


def _mark(key):
    """True the first time a notice key is seen (kept on disk, so a restart does not post it again)."""
    global _done_keys
    if _done_keys is None:
        _done_keys = _posted()
    if key in _done_keys:
        return False
    _done_keys.add(key)
    keep = sorted(_done_keys)[-300:]
    try:
        POSTED.parent.mkdir(parents=True, exist_ok=True)
        POSTED.write_text(json.dumps(keep), encoding="utf-8")
    except OSError:
        pass
    return True


WEEKDAY_BN = ["সোমবার", "মঙ্গলবার", "বুধবার", "বৃহস্পতিবার", "শুক্রবার", "শনিবার", "রবিবার"]
WEEKDAY_EN = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"]


def _day_label(ts):
    g = time.gmtime(ts + BD_OFFSET)
    return time.strftime("%d %b %Y", g).upper() + "  ·  " + WEEKDAY_EN[g.tm_wday]


def _when(ts):
    """Next signal start, e.g. ('সোমবার, দুপুর ২:০০' , 'MONDAY  ·  2:00 PM')."""
    g = time.gmtime(ts + BD_OFFSET)
    h12 = (g.tm_hour % 12) or 12
    en = f"{WEEKDAY_EN[g.tm_wday]}  ·  {h12}:{g.tm_min:02d} {'PM' if g.tm_hour >= 12 else 'AM'}"
    return f"{WEEKDAY_BN[g.tm_wday]}, {time.strftime('%H:%M', g)}", en


def _picture_job(png, caption):
    if not (png and _photo(None, caption, data=png)):
        _send(None, caption)


def _album_job(pngs, caption):
    """Several pictures as one album (the caption under the first); one picture -> a normal photo."""
    if not pngs:
        _send(None, caption)
        return
    if len(pngs) == 1:
        _picture_job(pngs[0], caption)
        return
    media = [{"type": "photo", "media": f"attach://p{i}"} for i in range(len(pngs[:10]))]
    media[0].update(caption=caption, parse_mode="HTML")
    files = [(f"p{i}", f"p{i}.png", d) for i, d in enumerate(pngs[:10])]
    try:
        res = _api_file("sendMediaGroup", {"chat_id": CHAT, "media": json.dumps(media)}, *files[0], more=files[1:])
        if res.get("ok"):
            status["sent"] += 1
            status["error"] = None
            return
        status["error"] = res.get("description", "unknown error")
    except Exception as exc:
        status["error"] = _hide(exc)
    _send(None, caption)


HOURS_TEXT = (f"🕑 <b>সিগন্যালের সময়</b>\n{LINE}\n"
              "📅 সোমবার – শুক্রবার\n"
              "⏰ দুপুর <b>২:০০</b> থেকে রাত <b>১১:৩০</b> 🇧🇩\n"
              "🚫 শনিবার, রবিবার আর ব্যাংক হলিডে বন্ধ\n"
              "⌛ ১ মিনিটের ট্রেড · 🔁 ১ ধাপ MTG\n"
              "⚠️ বড় নিউজের ১৫ মিনিট আগে ও পরে সিগন্যাল আসে না\n"
              f"{LINE}\n📩 @TraderSadnan")


def _hours_job():
    """Post the signal-hours picture and pin it on top of the channel (user: whoever comes in, in the
    morning or after 11:30 PM, sees when the signals run)."""
    png = tg_chart.render_notice("hours", "SIGNAL HOURS", "MONDAY - FRIDAY  ·  BANGLADESH TIME",
                                 ["SAT, SUN & BANK HOLIDAYS: CLOSED", "1 MINUTE TRADES  ·  1 STEP MTG"],
                                 big="2:00 PM - 11:30 PM", big_size=78)
    if png and _photo("hours", HOURS_TEXT, data=png):
        pass
    else:
        _send("hours", HOURS_TEXT)
    if _msg_id.get("hours"):
        res = _api("pinChatMessage", {"chat_id": CHAT, "message_id": _msg_id["hours"], "disable_notification": "true"})
        if not res.get("ok"):
            status["error"] = "pin: " + str(res.get("description"))


def news_caption(nt, items, view):
    rows = "".join(f"{_flags(p)} <b>{p[:3]}/{p[3:6]}</b> — {'⬆️ <b>UP</b>' if d == 'up' else '⬇️ <b>DOWN</b>'}\n"
                   for p, d in view["pairs"])
    news = "".join(f"📰 {n.get('cur', '')} · {n.get('title', '')}\n" for n in items[:4])
    why = f"📌 {view['why']}\n" if view.get("why") else ""
    return (f"📢 <b>নিউজ সিগন্যাল</b>\n{LINE}\n🕒 নিউজ: <b>{_hm(nt)}</b> (BD টাইম) 🇧🇩\n{news}{LINE}\n"
            f"{rows}{why}{LINE}\n📩 @TraderSadnan")


NEWS_RESULT = {"win": "✅ WIN", "loss": "❌ LOSS", "draw": "➖ DRAW"}   # no MTG for the news signal (user)


def news_result(nt, view):
    """The news signal's result to the channel (only if its picture went out there)."""
    if not (enabled and f"newsview:{nt}" in (_done_keys if _done_keys is not None else _posted())):
        return
    rows = [r for r in view.get("results") or [] if r[2] in NEWS_RESULT]
    if not rows or not _mark(f"newsres:{nt}"):
        return
    wins = sum(1 for r in rows if r[2] == "win")
    text = (f"📊 <b>নিউজ সিগন্যাল রেজাল্ট — {_hm(nt)}</b> 🇧🇩\n{LINE}\n" +
            "".join(f"{_flags(p)} <b>{p[:3]}/{p[3:6]}</b> {'⬆️' if w == 'up' else '⬇️'} — {NEWS_RESULT[r]}\n" for p, w, r in rows) +
            f"{LINE}\n🏆 {len(rows)}টার মধ্যে <b>{wins}টা WIN</b>\n📩 @TraderSadnan")
    _push(_send, None, text)


_warm = 0


def tick(now, trades, final_of, holiday, news, next_open):
    """Called on every tracker pass (server.py): news warnings, market-closed / bank-holiday notices
    and the daily report (user, 2026-12-23). Cheap when there is nothing to send."""
    global _news
    _news = list(news or [])
    if not enabled:
        return
    global _warm
    if 25 <= now % 60 < 48 and now - _warm > 50 and TG_FROM <= _bd_min(now + 60) < TG_TO:
        _warm = now                      # wake the Telegram connection before the :50 lock: the card goes out quicker
        _push(_api, "getMe")
    if NOTICES and _mark("hours:v1"):    # once: the pinned signal-hours post
        _push(_hours_job)
    m, day = _bd_min(now), _bd_day(now)
    wd = time.gmtime(now + BD_OFFSET).tm_wday
    off = "weekend" if wd >= 5 else "holiday" if holiday else None
    if NOTICES and off and NOTICE_AT <= m < TG_TO and _mark("off:" + day):
        nxt = next_open()
        bn, en = _when(nxt) if nxt else (None, None)
        back = [f"BACK ON {en} BD TIME"] if en else []
        again = f"✅ আবার সিগন্যাল: <b>{bn}</b> 🇧🇩\n" if bn else ""
        if off == "weekend":
            png = tg_chart.render_notice("off", "MARKET CLOSED", _day_label(now), ["NO SIGNALS TODAY"] + back)
            cap = (f"🚫 <b>আজ মার্কেট বন্ধ — {WEEKDAY_BN[wd]}</b>\n{LINE}\n"
                   f"শনিবার আর রবিবার মার্কেট বন্ধ থাকে, আজ কোনো সিগন্যাল আসবে না।\n{again}{LINE}\n📩 @TraderSadnan")
        else:
            names = " ও ".join(holiday.get("sessions") or []) or "লন্ডন / নিউ ইয়র্ক"
            en_names = " & ".join({"লন্ডন": "LONDON", "নিউ ইয়র্ক": "NEW YORK"}.get(x, x) for x in holiday.get("sessions") or []) or "MARKET"
            png = tg_chart.render_notice("holiday", "BANK HOLIDAY", _day_label(now),
                                         [f"{en_names} CLOSED", "NO SIGNALS TODAY"] + back)
            cap = (f"🏦 <b>আজ ব্যাংক হলিডে</b>\n{LINE}\n"
                   f"{names} মার্কেট বন্ধ, আজ কোনো সিগন্যাল আসবে না।\n{again}{LINE}\n📩 @TraderSadnan")
        _push(_picture_job, png, cap)
    if NOTICES and not off:
        groups = {}
        for n in _news:
            groups.setdefault(n["t"], []).append(n)
        for nt, items in sorted(groups.items()):
            sec = (nt + BD_OFFSET) % 86400
            if not (nt - NEWS_WARN <= now < nt and TG_FROM * 60 < sec + NEWS_GAP and sec - NEWS_GAP < TG_TO * 60):
                continue
            if not _mark(f"news:{nt}"):
                continue
            a, b = _hm(nt - NEWS_GAP), _hm(nt + NEWS_GAP)
            titles = [f"{n.get('cur', '')} · {n.get('title', '')}" for n in items]
            png = tg_chart.render_notice("news", "NEWS ALERT", titles[0].upper()[:44] + (f"  +{len(titles) - 1}" if len(titles) > 1 else ""),
                                         [f"NO TRADING  {a} - {b}", "NO SIGNALS IN THIS TIME"], big=_hm(nt))
            cap = (f"⚠️ <b>নিউজ সতর্কতা</b>\n{LINE}\n"
                   f"🕒 নিউজ: <b>{_hm(nt)}</b> 🇧🇩\n" + "".join(f"📰 {x}\n" for x in titles[:4]) +
                   f"⛔ <b>{a} – {b}</b> ট্রেড করবেন না।\nএই সময়ে চ্যানেলে কোনো সিগন্যাল আসবে না।\n{LINE}\n📩 @TraderSadnan")
            _push(_picture_job, png, cap)
    if NOTICES and not off:
        # user: 5 minutes before each red news, a picture with the news, its BD time and UP / DOWN per pair
        for nt, items in sorted(groups.items()):
            sec = (nt + BD_OFFSET) % 86400
            if not (nt - news_view.POST_BEFORE <= now < nt - 60 and TG_FROM * 60 < sec + NEWS_GAP and sec - NEWS_GAP < TG_TO * 60):
                continue
            view = news_view.get(nt, now)
            if not view or not _mark(f"newsview:{nt}"):
                continue
            png = tg_chart.render_news_signal(_hm(nt), items, view["pairs"])
            _push(_picture_job, png, news_caption(nt, items, view))
    if not off and m >= TG_TO and f"close:{day}" not in (_done_keys if _done_keys is not None else _posted()):
        # user: after 11:30 PM no new signal; once the last channel signal's result (MTG too) is in,
        # say the session is closed for today, then send the daily report
        rows = [{"t": t["entryTime"], "pair": t["pair"], "dir": t["dir"], "final": final_of(t)}
                for t in trades if t.get("tg") and _bd_day(t["entryTime"]) == day]
        if any(r["final"] in ("pending", "mtgPending") for r in rows) and m < TG_TO + 10:
            return                       # a result is still coming: wait for it (10 minutes at most)
        _mark(f"close:{day}")
        nxt = next_open()
        bn, en = _when(nxt) if nxt else (None, None)
        if NOTICES:
            png = tg_chart.render_notice("closed", "SESSION CLOSED", _day_label(now),
                                         ["SIGNALS: 2:00 PM - 11:30 PM BD TIME", "NO MORE SIGNALS TODAY"] +
                                         ([f"NEXT: {en}"] if en else []))
            cap = (f"🌙 <b>আজকের সেশন শেষ</b>\n{LINE}\n"
                   f"আমাদের সিগন্যাল দুপুর <b>২:০০</b> থেকে রাত <b>১১:৩০</b> পর্যন্ত 🇧🇩\n"
                   f"আজ আর কোনো সিগন্যাল আসবে না।\n" +
                   (f"✅ পরের সেশন: <b>{bn}</b>\n" if bn else "") + f"{LINE}\n📩 @TraderSadnan")
            _push(_picture_job, png, cap)
        rows = [r for r in rows if r["final"] in tg_chart.RESULT_LABEL]
        if not (DAILY and rows) or not _mark(f"daily:{day}"):
            return
        wins = sum(1 for r in rows if r["final"] in ("win", "mtgWin"))
        w1 = sum(1 for r in rows if r["final"] == "win")
        losses = sum(1 for r in rows if r["final"] == "mtgLoss")
        dec = wins + losses
        wp = round(100 * wins / dec) if dec else 0
        cap = (f"📊 <b>দিনের রিপোর্ট — {time.strftime('%d %b %Y', time.gmtime(now + BD_OFFSET))}</b>\n{LINE}\n"
               f"📈 মোট সিগন্যাল: <b>{len(rows)}</b>\n"
               f"✅ WIN: <b>{wins}</b> (প্রথম ট্রেডে {w1}, MTG-তে {wins - w1})\n"
               f"❌ LOSS: <b>{losses}</b>   ➖ DRAW: <b>{len(rows) - dec}</b>\n"
               f"🏆 জয়ের হার: <b>{wp}%</b>  ·  হার: <b>{100 - wp if dec else 0}%</b>\n{LINE}\n📩 @TraderSadnan")
        _push(_album_job, tg_chart.render_daily(_day_label(now), rows), cap)


def _cli():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "test"
    if not TOKEN:
        print("TELEGRAM_BOT_TOKEN is not set.")
        return
    if cmd == "stickers":
        res = _api("getUpdates")
        found = []
        for u in res.get("result", []):
            for k in ("message", "channel_post"):
                st = (u.get(k) or {}).get("sticker")
                if st:
                    found.append((st["file_id"], st.get("emoji", ""), st.get("set_name", "")))
        if not res.get("ok"):
            print("Telegram says:", res.get("description"))
        elif not found:
            print("No stickers yet. Send your UP and DOWN stickers to the bot (or post them in the channel), then run this again.")
        for fid, emoji, pack in found:
            print(f"{emoji} {pack}\n  {fid}")
        return
    if cmd == "pin":   # post the signal-hours picture again and pin it
        if not CHAT:
            print("TELEGRAM_CHAT_ID is not set.")
            return
        _hours_job()
        print("Pinned - check the channel." if not status["error"] else f"Telegram says: {status['error']}")
        return
    if cmd == "find":
        res = _api("getUpdates", {"allowed_updates": json.dumps(["channel_post", "message", "my_chat_member"])})
        seen = {}
        for u in res.get("result", []):
            for k in ("channel_post", "message", "my_chat_member"):
                chat = (u.get(k) or {}).get("chat")
                if chat:
                    seen[chat["id"]] = chat.get("title") or chat.get("username") or chat.get("first_name")
        if not res.get("ok"):
            print("Telegram says:", res.get("description"))
        elif not seen:
            print("No chats yet. Add the bot to the channel as admin, post any message there, then run this again.")
        for cid, title in seen.items():
            print(f"TELEGRAM_CHAT_ID={cid}    ({title})")
        return
    if not CHAT:
        print("TELEGRAM_CHAT_ID is not set.")
        return
    res = _api("sendMessage", {"chat_id": CHAT, "text": "✅ Trader Sadnan সিগন্যাল বট চালু হয়েছে।"})
    print("OK - check the channel." if res.get("ok") else f"Telegram says: {res.get('description')}")
    for side, fid in STICKER.items():
        if fid:
            r = _api("sendSticker", {"chat_id": CHAT, "sticker": fid})
            print(f"{side} sticker:", "OK" if r.get("ok") else r.get("description"))


if __name__ == "__main__":
    _cli()
