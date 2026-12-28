"""Yahoo 1-minute candles of the 20 real pairs: the fallback price feed of the six-model signal (user,
2026-12-24: "যদি কেউ অ্যাক্টিভ না থাকে, তখন তুমি Yahoo এবং আদার ফ্রি সোর্স থেকে সিগন্যাল দিবা").

Used only for a pair that has no Quotex prices (no browser with the extension, server login down). LOWER
ACCURACY: the same six models fed Yahoo candles and judged on Quotex gave 50.5 % first trade / 74.2 % with
1 MTG in the 12-day walk-forward test, against 57.7 % / 77.8 % on Quotex's own candles (break-even 55.6 %).
Signals from here are marked feed "yahoo" on the site and on Telegram.

At start: KEEP_DAYS of Yahoo 1-minute candles (chart API, 7-day pieces), then every minute the last hour
again for every pair (second ~3 and ~8, so the candle that has just closed is in). EURUSD, GBPUSD and AUDUSD
come from Yahoo as one price a minute; as in the test, their open is the previous close.
"""
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

KEEP_DAYS = float(os.environ.get("SIX_HISTORY_DAYS", "10")) + 6   # + the 5 days the Yahoo cut-offs are set from
CHART = "https://query1.finance.yahoo.com/v8/finance/chart/"
FLAT = ("EURUSD", "GBPUSD", "AUDUSD")      # one price a minute on Yahoo
LIVE_MIN_SAMPLES = 5      # prices seen in the running candle before it may be used
LIVE_MAX_AGE = 15         # ... and the newest one at most this many seconds old
SAVE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "yahoo_bars.json")

_lock = threading.Lock()
_bars = {}      # pair -> {minute: [o, h, l, c]} (Yahoo's own o/h/l/c; FLAT pairs rebuilt in snapshot)
_live = {}      # pair -> [minute, o, h, l, c, samples, last tick time]: the running candle, from fast_feed's 3 s polls
_pairs = []
status = {"loaded": {}, "error": None, "polls": 0}


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def _fetch(pair, start, end):
    """{minute: [o, h, l, c]} of the finished candles between start and end (unix seconds)."""
    q = urllib.parse.urlencode({"interval": "1m", "period1": int(start), "period2": int(end),
                                "includePrePost": "false"})
    res = (_get(f"{CHART}{pair}=X?{q}").get("chart") or {}).get("result") or []
    if not res:
        return {}
    ts = res[0].get("timestamp") or []
    qt = ((res[0].get("indicators") or {}).get("quote") or [{}])[0]
    running = int(time.time()) // 60 * 60
    out = {}
    for i, t in enumerate(ts):
        try:
            o, h, l, c = (float(qt[k][i]) for k in ("open", "high", "low", "close"))
        except (TypeError, ValueError, KeyError, IndexError):
            continue                     # Yahoo sends null rows
        m = int(t) // 60 * 60
        if m < running and c > 0:
            out[m] = [o, h, l, c]
    return out


def _add(pair, rows):
    if not rows:
        return
    with _lock:
        b = _bars.setdefault(pair, {})
        b.update(rows)
        if len(b) > KEEP_DAYS * 1440 + 600:
            lo = time.time() - KEEP_DAYS * 86400 - 3600
            for m in [m for m in b if m < lo]:
                del b[m]
        status["loaded"][pair] = len(b)


def _history(pair):
    with _lock:
        b = _bars.get(pair) or {}
        have = max(b) if b else 0
    end = time.time()
    start = max(end - KEEP_DAYS * 86400, have - 3600)
    while start < end - 60:
        stop = min(start + 7 * 86400, end)
        for _ in range(3):
            try:
                _add(pair, _fetch(pair, start, stop))
                break
            except Exception as exc:
                status["error"] = f"{pair}: {str(exc)[:80]}"
                time.sleep(3)
        start = stop
        time.sleep(0.5)


def _poll(pool):
    end = time.time()

    def one(p):
        try:
            _add(p, _fetch(p, end - 3600, end + 60))
        except Exception as exc:
            status["error"] = f"{p}: {str(exc)[:80]}"
    list(pool.map(one, _pairs))
    status["polls"] += 1


def _loop():
    load_saved()
    for p in _pairs:
        _history(p)
    try:
        save()
    except Exception as exc:
        status["error"] = f"save: {exc}"
    pool = ThreadPoolExecutor(5)
    last_save = time.time()
    while True:
        s = time.time() % 60
        wait = (63 - s) % 60 if s >= 8 else (3 - s if s < 3 else 8 - s)   # second 3 and second 8 of every minute
        time.sleep(max(wait, 0.2))
        _poll(pool)
        if time.time() - last_save > 600:
            try:
                save()
            except Exception as exc:
                status["error"] = f"save: {exc}"
            last_save = time.time()


def start(pairs):
    _pairs[:] = list(pairs)
    threading.Thread(target=_loop, name="yahoo-bars", daemon=True).start()


def save():
    with _lock:
        data = {p: [[m, *v] for m, v in sorted(b.items())] for p, b in _bars.items() if b}
    if not data:
        return
    os.makedirs(os.path.dirname(SAVE_FILE), exist_ok=True)
    tmp = SAVE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(tmp, SAVE_FILE)


def load_saved():
    try:
        with open(SAVE_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return 0
    lo = time.time() - KEEP_DAYS * 86400 - 3600
    for p, rows in data.items():
        _add(p, {int(r[0]): list(r[1:5]) for r in rows if r[0] >= lo})
    return len(data)


def snapshot(lo, hi):
    """{pair: {minute: (o, h, l, c)}} like ml_live.snapshot; FLAT pairs get open = previous close."""
    with _lock:
        raw = {p: sorted((m, v) for m, v in b.items() if lo - 60 <= m <= hi) for p, b in _bars.items() if b}
    out = {}
    for p, rows in raw.items():
        d = {}
        prev = None
        for m, (o, h, l, c) in rows:
            if p in FLAT:
                o = prev[1] if prev and prev[0] == m - 60 else c
                h, l = max(o, h, c), min(o, l, c)
            prev = (m, c)
            if m >= lo:
                d[m] = (o, h, l, c)
        out[p] = d
    return out


def closes(pair, minutes):
    """{minute: close} of these minutes, one pair only (quick: no sorting of every pair)."""
    with _lock:
        b = _bars.get(pair) or {}
        return {m: b[m][3] for m in minutes if m in b}


def has(pair, minute):
    with _lock:
        return minute in (_bars.get(pair) or {})


def days_of_history(pair, now):
    with _lock:
        b = _bars.get(pair)
        return (now - min(b)) / 86400 if b else 0.0


def add_live(pair, price, tick):
    """A live Yahoo price (fast_feed.on_yahoo): builds the running candle for the signal at second 50."""
    if pair not in _pairs or price <= 0:
        return
    m = int(tick) // 60 * 60
    with _lock:
        r = _live.get(pair)
        if r is None or m > r[0]:
            _live[pair] = [m, price, price, price, price, 1, tick]
        elif m == r[0] and tick >= r[6]:
            r[2], r[3], r[4] = max(r[2], price), min(r[3], price), price
            r[5], r[6] = r[5] + 1, tick


def running(pair, minute, now):
    """The running candle (o, h, l, c) of `minute`, or None when Yahoo's price for it is missing or old.
    Its open is the previous close when that is known: the first poll comes up to 3 s into the minute."""
    with _lock:
        r = _live.get(pair)
        if not r or r[0] != minute or r[5] < LIVE_MIN_SAMPLES or now - r[6] > LIVE_MAX_AGE:
            return None
        prev = (_bars.get(pair) or {}).get(minute - 60)
        o = prev[3] if prev else r[1]
        return (o, max(o, r[2]), min(o, r[3]), r[4])


def price(pair):
    with _lock:
        b = _bars.get(pair)
        return b[max(b)][3] if b else None


def info():
    with _lock:
        return {"pairs": len([p for p in _bars if _bars[p]]), "polls": status["polls"], "error": status["error"]}
