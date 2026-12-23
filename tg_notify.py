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
"""

import json
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import clock      # same corrected clock the server locks signals with
import tg_chart   # result chart picture (needs Pillow; skipped without it)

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


def _signal_text(t):
    """Signal post (user, 2026-12-23): divider lines, big coloured direction, flags + bold pair,
    bold entry time, strength as stars instead of logic names, @TraderSadnan at the end."""
    up = t["dir"] == "up"
    head = "🔥🔥 <b>SUPER SIGNAL</b> 🔥🔥" if t.get("super") else "🔔 <b>NEW SIGNAL</b> 🔔"
    arrow = "🟢🟢 <b>UP ⬆️ CALL</b>" if up else "🔴🔴 <b>DOWN ⬇️ PUT</b>"
    stars = max(1, min(5, int(t.get("stars") or 0)))
    return (f"{head}\n{LINE}\n"
            f"{_flags(t['pair'])} <b>{_pair(t['pair'])}</b>\n"
            f"{arrow}\n{LINE}\n"
            f"⏰ এন্ট্রি: <b>{_hm(t['entryTime'])}</b> 🇧🇩\n"
            f"⌛ মেয়াদ: <b>১ মিনিট</b>\n"
            f"🔁 MTG: <b>১ ধাপ, একই দিকে</b>\n"
            f"💪 শক্তি: {'⭐' * stars}\n"
            f"⚠️ পেয়ারের রিটার্ন <b>৮০% বা বেশি</b> থাকলে তবেই নিন\n{LINE}\n"   # user: take it only at 80%+ payout
            "📩 @TraderSadnan")   # user: their Telegram username, tap to message them


RESULT_TEXT = {
    "win": "✅ <b>WIN</b> — প্রথম ট্রেডেই জয়",
    "mtgWin": "✅ <b>WIN (MTG)</b> — MTG-তে জয়",
    "draw": "➖ <b>DRAW</b> — সমান সমান",
    "mtgDraw": "➖ <b>DRAW (MTG)</b>",
    "mtgLoss": "❌ <b>LOSS</b> — MTG-তেও হার",
}


def _api(method, params=None):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    data = urllib.parse.urlencode(params or {}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=15) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:   # Telegram explains the problem in the body (wrong chat id, not admin...)
        try:
            return json.loads(e.read().decode())
        except Exception:
            raise e


def _api_file(method, params, field, name, data):
    """POST with one uploaded file (multipart/form-data)."""
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    b = uuid.uuid4().hex
    body = b""
    for k, v in params.items():
        body += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    body += (f'--{b}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
             f"Content-Type: application/octet-stream\r\n\r\n").encode() + data + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:
            raise e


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
    text = _signal_text(t)
    p = t["pair"][:-4] if t["pair"].endswith("_otc") else t["pair"]
    path = CARD_DIR / f"{p}-{t['dir']}-{1 if t.get('super') else 0}.jpg"
    if CARDS and path.exists():
        timed = tg_chart.card_with_time(path, _hm(t["entryTime"]))   # user: the entry time on the card
        if timed and _photo(t["id"], text, data=timed, name="card.jpg"):
            return
        if _photo(t["id"], text, path=path):                          # no Pillow: the card without the time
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
            if callable(job[0]):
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


def wanted(t):
    return enabled and (t.get("super") or not ONLY_SUPER)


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
