"""Fast live prices for the real market (user, 2026-12-22: prices must be 1-3 seconds fresh).

Yahoo's 1-minute data, which server.py downloads every few seconds, is often 20-120 s behind for
some pairs (EURUSD/GBPUSD and AUDUSD/NZDUSD update in batches), and its servers sometimes answer
with an old cached copy. So the live price comes from here:

  * TrueFX (free, no login): 10 major pairs, about 1 s fresh, 5 decimals. Polled every second.
  * Every other pair: Yahoo's spark endpoint with a cache-busting parameter (no old cached copy).
    Polled every 3 s. Yahoo's own tick time is kept, so a pair Yahoo has not updated shows its
    real age.

It also keeps the close of every finished minute (the last price seen in the minute's final
seconds), so results can be checked right after the candle closes.
"""

import json
import threading
import time
import urllib.parse
import urllib.request

import clock   # internet-corrected time, so prices land in the right 1-minute candle

TRUEFX_URL = "https://webrates.truefx.com/rates/connect.html?f=csv"
# Backup feed, free and without a key: Kraken's fiat pairs (5 decimals). Used when TrueFX stands still,
# and its own closes let a result be compared when another feed is stuck (user, 2026-12-23).
KRAKEN_URL = "https://api.kraken.com/0/public/Ticker?pair=EURUSD,GBPUSD,USDJPY,USDCHF,USDCAD,AUDUSD"
KRAKEN_EVERY = 2.0
YAHOO_URL = "https://query2.finance.yahoo.com/v7/finance/spark"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Cache-Control": "no-cache"}
TRUEFX_EVERY = 1.0        # seconds between TrueFX polls
TRUEFX_EDGE = 0.4         # ... and around each candle close (second 57 to 1), so the close price is exact
YAHOO_EVERY = 3.0         # seconds between Yahoo polls (gentle, so Yahoo does not block us)
MAX_BACKOFF = 60          # after errors, wait up to this long between tries
CLOSE_FROM = 55           # a minute's close counts only if a price was seen at second >= 55
CLOSE_MAX_AGE = 10        # ... and that price was at most this old
KEEP_MINUTES = 240

_lock = threading.Lock()
_live = {}       # pair -> (price, fresh_at, seen_at, source)
_closes = {}     # pair -> {minute: (price, seen_at, fresh_at, raw, source)}
_status = {"truefx": 0.0, "yahoo": 0.0, "kraken": 0.0, "errors": {}}
_by_src = {}     # pair -> source -> {minute: (raw price, seen_at, fresh_at)}: every feed's own closes
_pairs = []
_started = False
_raw_truefx = {}   # pair -> (raw mid, seen_at)
_raw_yahoo = {}    # pair -> (Yahoo price, its tick time): NZD/JPY is the NZD leg of the fine crosses
_fine = {}         # pair -> when it was last priced from TrueFX legs (Yahoo's own 4-digit price is then skipped)
on_yahoo = None    # called with (pair, Yahoo price, its tick time) at every poll: yahoo_bars' running candle
_offset = {}       # pair -> Yahoo price minus TrueFX mid (smoothed): keeps live prices on Yahoo's scale,
                   # because the indicators run on Yahoo's history (TrueFX read 0.3-1.2 pips higher)


def start(pairs):
    global _started
    if _started:
        return
    _started = True
    _pairs[:] = list(pairs)
    for name, every, fn in (("truefx", TRUEFX_EVERY, _poll_truefx), ("yahoo", YAHOO_EVERY, _poll_yahoo),
                            ("kraken", KRAKEN_EVERY, _poll_kraken)):
        threading.Thread(target=_loop, args=(name, every, fn), daemon=True, name=f"fast-{name}").start()


def _loop(name, every, fn):
    base = every
    wait = every
    while True:
        if name == "truefx":
            sec = clock.now() % 60
            every = TRUEFX_EDGE if sec >= 57 or sec < 1 else base
        t0 = clock.now()
        try:
            fn()
            _status[name] = clock.now()
            _status["errors"].pop(name, None)
            wait = every
        except Exception as exc:   # keep trying, slower, and never let the thread die
            _status["errors"][name] = str(exc)[:200]
            wait = min(max(wait * 2, every * 2), MAX_BACKOFF)
        time.sleep(max(0.2, wait - (clock.now() - t0)))


def _get(url):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.read()


def _note(pair, price, fresh_at, source, raw=None):
    """fresh_at = when this price was known to be current (TrueFX: now; Yahoo: its tick time).
    raw = the feed's own price, without the Yahoo offset: what the results compare (user, 2026-12-23)."""
    now = clock.now()
    fresh_at = min(fresh_at, now)
    minute = int(now) // 60 * 60
    with _lock:
        _live[pair] = (price, fresh_at, now, source)
        c = _closes.setdefault(pair, {})
        c[minute] = (price, now, fresh_at, price if raw is None else raw, source)
    _note_src(pair, price if raw is None else raw, fresh_at, source)


def _note_src(pair, raw, fresh_at, source):
    """A feed's own close for this minute (kept per source, so two feeds never get mixed in one result)."""
    now = clock.now()
    minute = int(now) // 60 * 60
    with _lock:
        c = _by_src.setdefault(pair, {}).setdefault(source, {})
        c[minute] = (raw, now, min(fresh_at, now))
        if len(c) > KEEP_MINUTES:
            for k in sorted(c)[:-KEEP_MINUTES]:
                del c[k]
        if len(c) > KEEP_MINUTES:
            for k in sorted(c)[:-KEEP_MINUTES]:
                del c[k]


def _poll_truefx():
    rows = _get(TRUEFX_URL).decode("ascii", "replace").strip().splitlines()
    wanted = set(_pairs)
    got = 0
    for row in rows:
        f = row.split(",")
        if len(f) < 6:
            continue
        pair = f[0].replace("/", "")
        if pair not in wanted:
            continue
        bid, ask = float(f[2] + f[3]), float(f[4] + f[5])
        if bid > 0 and ask > 0:
            mid = (bid + ask) / 2
            _raw_truefx[pair] = (mid, clock.now())
            _note(pair, mid + _offset.get(pair, 0.0), clock.now(), "truefx", mid)   # the feed is live
            got += 1
    if not got:
        raise RuntimeError("TrueFX answered without prices")
    _fine_crosses()


def _fine_crosses():
    """Pairs TrueFX does not carry (GBPCAD, CADCHF, ...) priced from two TrueFX pairs through USD, with
    5 decimals. Yahoo quotes them with only 4, so a small move read as the same price and the trade
    showed DRAW (user, 2026-12-23: compare the prices, a draw only when it really is one).
    NZD comes from Yahoo's NZD/JPY (3 decimals on a JPY pair is fine) times TrueFX's USD/JPY."""
    now = clock.now()
    leg = {}
    for pair, (mid, seen) in list(_raw_truefx.items()):
        if now - seen < 3:
            leg[pair] = (mid + _offset.get(pair, 0.0), mid)      # (on Yahoo's scale, raw)
    usd = {"USD": (1.0, 1.0, now)}                               # currency -> (value, raw value, fresh_at)
    for cur in ("EUR", "GBP", "AUD"):
        if cur + "USD" in leg:
            usd[cur] = (*leg[cur + "USD"], now)
    for cur in ("JPY", "CHF", "CAD"):
        if "USD" + cur in leg:
            v, r = leg["USD" + cur]
            usd[cur] = (1 / v, 1 / r, now)
    nz = _raw_yahoo.get("NZDJPY")
    if nz and "JPY" in usd and now - nz[1] < 30:
        usd["NZD"] = (nz[0] * usd["JPY"][0], nz[0] * usd["JPY"][1], nz[1])
    for pair in _pairs:
        a, b = pair[:3], pair[3:6]
        if pair in leg or pair == "NZDJPY" or a not in usd or b not in usd:
            continue
        _note(pair, usd[a][0] / usd[b][0], min(usd[a][2], usd[b][2]), "truefx", usd[a][1] / usd[b][1])
        _fine[pair] = now


def _usd_legs(legs, now):
    """{currency: (price in USD, fresh_at)} from USD pairs {pair: price}; NZD from Yahoo's NZD/JPY."""
    usd = {"USD": (1.0, now)}
    for cur in ("EUR", "GBP", "AUD"):
        if cur + "USD" in legs:
            usd[cur] = (legs[cur + "USD"], now)
    for cur in ("JPY", "CHF", "CAD"):
        if "USD" + cur in legs:
            usd[cur] = (1 / legs["USD" + cur], now)
    nz = _raw_yahoo.get("NZDJPY")
    if nz and "JPY" in usd and now - nz[1] < 30:
        usd["NZD"] = (nz[0] * usd["JPY"][0], nz[1])
    return usd


def _poll_kraken():
    data = json.loads(_get(KRAKEN_URL))
    if data.get("error"):
        raise RuntimeError(",".join(data["error"]))
    now = clock.now()
    legs = {}
    for key, row in (data.get("result") or {}).items():
        pair = key[1:4] + key[5:8] if len(key) == 8 and key[0] == "Z" else key   # ZEURZUSD -> EURUSD
        bid, ask = float(row["b"][0]), float(row["a"][0])
        if bid > 0 and ask > 0:
            legs[pair] = (bid + ask) / 2
    if not legs:
        raise RuntimeError("Kraken answered without prices")
    usd = _usd_legs(legs, now)
    backup = not _truefx_ok()              # TrueFX stands still: Kraken gives the live price too
    for pair in _pairs:
        a, b = pair[:3], pair[3:6]
        if a not in usd or b not in usd or (pair == "NZDJPY"):
            continue
        price, fresh = usd[a][0] / usd[b][0], min(usd[a][1], usd[b][1])
        if backup:
            _note(pair, price, fresh, "kraken")
        else:
            _note_src(pair, price, fresh, "kraken")


def _truefx_ok():
    return clock.now() - _status["truefx"] < 5


def _poll_yahoo():
    # all pairs are asked: TrueFX pairs only to measure the Yahoo-TrueFX gap, the rest for their price
    use_truefx = _truefx_ok()
    for i in range(0, len(_pairs), 20):
        q = urllib.parse.urlencode({"symbols": ",".join(p + "=X" for p in _pairs[i:i + 20]),
                                    "interval": "1m", "range": "5m", "_": str(time.time_ns())})
        payload = json.loads(_get(f"{YAHOO_URL}?{q}"))
        now = clock.now()
        for item in (payload.get("spark") or {}).get("result") or []:
            meta = ((item.get("response") or [{}])[0]).get("meta") or {}
            price, tick = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
            if not (price and tick):
                continue
            pair, price = item["symbol"].replace("=X", ""), float(price)
            _raw_yahoo[pair] = (price, float(tick))
            if on_yahoo:
                on_yahoo(pair, price, float(tick))
            if use_truefx and now - _fine.get(pair, 0) < 3:
                continue                 # priced with 5 decimals from TrueFX legs (_fine_crosses)
            raw = _raw_truefx.get(pair)
            if use_truefx and raw and now - raw[1] < 3:
                gap = price - raw[0]
                if now - tick <= 5 and abs(gap) < raw[0] * 0.0005:   # fresh Yahoo tick, sane gap
                    _offset[pair] = gap if pair not in _offset else _offset[pair] * 0.8 + gap * 0.2
                continue
            _note(pair, price, float(tick), "yahoo")


# ------------------------------------------------------------------ API ----

CROSS_AFTER = 8   # seconds: a pair older than this is worked out from two fresh pairs (NZDUSD = NZDJPY / USDJPY)


def _direct(pair, now):
    v = _live.get(pair)
    if not v or now - v[2] > 15:     # the poller itself stopped answering
        return None
    return v[0], now - v[1], v[3]


def _cross(pair, now):
    """Price of pair AB from two fresh pairs through a third currency C: AB = AC / BC."""
    a, b = pair[:3], pair[3:6]
    best = None
    for c in {p[:3] for p in _live} | {p[3:6] for p in _live}:
        if c in (a, b):
            continue
        legs = []
        for x in (a, b):
            d, r = _direct(x + c, now), _direct(c + x, now)
            leg = (d[0], d[1]) if d else (1 / r[0], r[1]) if r else None
            legs.append(leg)
        if None in legs:
            continue
        price, age = legs[0][0] / legs[1][0], max(legs[0][1], legs[1][1])
        if best is None or age < best[1]:
            best = (price, age, "cross")
    return best


def live(pair, max_age=None):
    """(price, age_seconds, source) or None. max_age: ignore prices older than this."""
    now = clock.now()
    with _lock:
        got = _direct(pair, now)
        if got is None or got[1] > CROSS_AFTER:
            cross = _cross(pair, now)
            if cross and (got is None or cross[1] < got[1]):
                got = cross
    if got is None or (max_age is not None and got[1] > max_age):
        return None
    return got


def closes(pair):
    """{minute: (close, at)} for finished minutes where a fresh price was seen in the final seconds.
    at = the moment that price was known to be current (real clock)."""
    now_minute = int(clock.now()) // 60 * 60
    with _lock:
        c = dict(_closes.get(pair) or {})
    return {m: (v[0], v[2]) for m, v in c.items()
            if m < now_minute and v[1] - m >= CLOSE_FROM and v[1] - v[2] <= CLOSE_MAX_AGE}


def source_closes(pair):
    """{source: {minute: raw close}} of every feed, each seen live in the minute's last seconds.
    A result compares two closes of ONE source only (user, 2026-12-23)."""
    now_minute = int(clock.now()) // 60 * 60
    with _lock:
        srcs = {k: dict(v) for k, v in (_by_src.get(pair) or {}).items()}
    return {k: {m: v[0] for m, v in c.items()
                if m < now_minute and v[1] - m >= CLOSE_FROM and v[1] - v[2] <= CLOSE_MAX_AGE}
            for k, c in srcs.items()}


def result_closes(pair):
    """{minute: (raw close, at, source)} for the results: the feed's own price (TrueFX: 5 decimals,
    no Yahoo offset), seen live in the minute's last seconds. A WIN / LOSS / DRAW compares two of these
    only when both came from the same source (user, 2026-12-23: compare the prices, else wait)."""
    now_minute = int(clock.now()) // 60 * 60
    with _lock:
        c = dict(_closes.get(pair) or {})
    return {m: (v[3], v[2], v[4]) for m, v in c.items()
            if m < now_minute and v[1] - m >= CLOSE_FROM and v[1] - v[2] <= CLOSE_MAX_AGE}


def status():
    now = clock.now()
    return {"truefx": round(now - _status["truefx"], 1) if _status["truefx"] else None,
            "kraken": round(now - _status["kraken"], 1) if _status["kraken"] else None,
            "yahoo": round(now - _status["yahoo"], 1) if _status["yahoo"] else None,
            "errors": dict(_status["errors"])}
