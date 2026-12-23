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

import clock      # same corrected clock the server locks signals with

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


def _hm(ts):
    return time.strftime("%H:%M", time.gmtime(ts + BD_OFFSET))


def _logics(t):
    keys = (t.get("checks") or {}).get("logics") or [t.get("kind")]
    return ", ".join(LOGIC[k] for k in keys if k in LOGIC)


def _signal_text(t):
    up = t["dir"] == "up"
    head = "🔥 <b>SUPER SIGNAL</b> 🔥" if t.get("super") else "🔔 <b>NEW SIGNAL</b>"
    arrow = "🟢 ⬆️ <b>UP (CALL)</b>" if up else "🔴 ⬇️ <b>DOWN (PUT)</b>"
    logics = _logics(t)
    return (f"{head}\n\n"
            f"💱 <b>{_pair(t['pair'])}</b>\n"
            f"{arrow}\n"
            f"⏰ এন্ট্রি: <b>{_hm(t['entryTime'])}</b> (বাংলাদেশ সময়)\n"
            f"⌛ মেয়াদ: ১ মিনিট\n"
            f"🔁 হারলে পরের মিনিটে একই দিকে ১টা MTG\n"
            + (f"🧠 {logics}\n" if logics else "") +
            "\n— @TraderSadnan")   # user: their Telegram username, tap to message them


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


def signal(t):
    """Call once, right when a signal is locked."""
    if wanted(t) and t["entryTime"] not in _minutes:   # the server locks the strongest first, so that one goes
        _minutes.add(t["entryTime"])
        _sent.add(t["id"])
        _push(t["id"], _signal_text(t))      # the signal text first, ~2-10 s before the entry minute
        st = (t.get("super") and STICKER.get("super" + t["dir"])) or STICKER.get(t["dir"])
        if st:   # then the UP / DOWN sticker right when the entry minute starts (user: "enter now" cue)
            delay = max(0.0, t["entryTime"] - clock.now() - STICKER_LEAD)
            timer = threading.Timer(delay, _push, args=(None, None, None, st))
            timer.daemon = True
            timer.start()


def mtg(t):
    """Call when the first trade lost: the MTG (same side, next minute) starts now."""
    if t["id"] not in _sent or t["id"] in _mtg or time.time() - t.get("entryTime", 0) > 180:
        return
    _mtg.add(t["id"])
    if STICKER.get("mtg"):
        _push(None, None, (_msg_id.get(t["id"]) if REPLY else None), STICKER["mtg"])
    arrow = "🟢 ⬆️ UP" if t["dir"] == "up" else "🔴 ⬇️ DOWN"
    _push(None, f"🔁 <b>MTG নিন — এখনই</b>\n💱 {_pair(t['pair'])} · একই দিকে {arrow}\n⌛ মেয়াদ: ১ মিনিট",
          (_msg_id.get(t["id"]) if REPLY else None))


def result(t, final):
    """Call with the trade's final result; sends once, and only for signals locked in this run."""
    if not RESULTS or t["id"] not in _sent or t["id"] in _done or final not in RESULT_TEXT:
        return   # a signal locked before a restart gets no MTG / result message (its signal never went out)
    _done.add(t["id"])
    st = STICKER.get({"win": "win", "mtgWin": "win", "mtgLoss": "loss"}.get(final, ""))
    if st:   # user: the WIN / LOSS sticker says it all - no extra result text
        _push(None, None, (_msg_id.get(t["id"]) if REPLY else None), st)
        return
    text = f"{RESULT_TEXT[final]}\n💱 {_pair(t['pair'])} · {_hm(t['entryTime'])}"   # draw, or no sticker set
    _push(None, text, (_msg_id.get(t["id"]) if REPLY else None))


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
