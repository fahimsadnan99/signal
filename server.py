"""
Multi-Timeframe Forex Signal server.

Free data: Yahoo Finance "spark" endpoint (no API key). One request fetches up
to 20 pairs, so a full refresh of 28 pairs is only a handful of requests.

Signals
  * TREND    - at least 3 of 1D/4H/1H/15m/5m agree and the 1m chart confirms
               -> trade the next candle with the trend (1-2 minute expiry).
  * REVERSAL - the trend runs straight into a STRONG support/resistance level
               (up-trend at strong resistance, down-trend at strong support)
               and the 1m push has stalled -> trade the bounce, against the trend.
               At a weak level there is no counter-trend trade: the trend signal stays.
  * RANGE    - no trend (fewer than 3 timeframes agree) and price sits on a
               support/resistance level with the 1m push stalled -> trade the bounce.

Stars (1-5) show how well the timeframes line up right now.
A backtest over the last ~5 days of 1-minute data (minute by minute, using only
the data known at that minute) is shown on the page for information only.

Run:  python server.py      then open http://localhost:8000
Only the Python standard library is used - nothing to install.
"""

import bisect
import gzip
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import crowd_feed  # Quotex prices posted by the users' own browsers (the Chrome extension), 2-3 checked per pair
import clock      # internet-corrected time for candle boundaries (this PC ran 0.65 s fast)
import fast_feed  # live prices 1-3 s fresh (TrueFX + Yahoo without old cached copies)
import ff_calendar  # Forex Factory: London + New York both on bank holiday = market off, red news = warning
import otc_feed   # optional Quotex OTC prices (off unless QUOTEX_EMAIL / QUOTEX_PASSWORD are set)
import news_view  # news signal: UP / DOWN per pair 5 min before red news (AI with ANTHROPIC_API_KEY, else forecast vs previous)
import tg_notify  # optional: send each locked signal + its result to a Telegram channel (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)
try:
    import ml_live   # the ML signal on Quotex's live prices (user, 2026-12-23: replaces the old rules)
except ImportError:  # numpy missing: the site still shows prices, but gives no signals
    ml_live = None
try:
    import yahoo_bars  # Yahoo 1-minute candles: six-model fallback for pairs without Quotex prices (lower accuracy)
except ImportError:
    yahoo_bars = None
try:
    import ml_six    # the six-model signal (user, 2026-12-24): ML4 ML8 ML5 ML7 ML11 ML6, decided at the close
except ImportError:  # numpy missing (ml_live) - scikit-learn is only needed when the models load
    ml_six = None

PORT = int(os.environ.get("PORT", "8000"))
HOST = os.environ.get("HOST", "127.0.0.1")   # VPS: HOST=0.0.0.0 (or keep 127.0.0.1 behind nginx)
PUBLIC_DIR = Path(__file__).parent / "public"

# --------------------------------------------------------------------------
# Settings you can change
# --------------------------------------------------------------------------

PAIRS = [
    "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD",
    "EURGBP", "EURJPY", "GBPJPY", "AUDJPY", "EURAUD", "EURCAD", "EURCHF",
    "GBPAUD", "GBPCAD", "GBPCHF", "AUDCAD", "AUDCHF", "AUDNZD", "CADJPY",
    "CHFJPY", "NZDJPY", "CADCHF", "GBPNZD", "EURNZD", "NZDCAD", "NZDCHF",
]

# Trend of one timeframe:
#   UP   = price > EMA(FAST) and EMA(FAST) > EMA(SLOW)
#   DOWN = price < EMA(FAST) and EMA(FAST) < EMA(SLOW)
#   otherwise SIDE (no clear trend)
EMA_FAST = 20
EMA_SLOW = 50

# Trend rule
HIGHER_TFS = ["1d", "4h", "1h", "15m", "5m"]
MIN_AGREE = 3
CONFIRM_TF = "1m"
SLOPE_BARS = 3   # 1m movement = price beyond EMA(FAST) and EMA(FAST) moving that way over these bars

# Support / resistance (from swing highs/lows of these timeframes)
SR_TFS = ["15m", "1h", "4h"]
SR_PIVOT_BARS = {"15m": 4, "1h": 3, "4h": 2}          # bars each side for a swing high/low
SR_WEIGHT = {"15m": 1, "1h": 2, "4h": 3}              # a 4H swing counts more than a 15m one
SR_LOOKBACK_DAYS = {"15m": 3, "1h": 15, "4h": 45}
SR_ZONE_ATR = 0.5       # swings closer than this x (average 1H move) form one level
SR_NEAR_ATR = 0.5       # price within this x (average 1H move) of a level = "at the level"
SR_MIN_STRENGTH = 4     # weaker than this is ignored
SR_STRONG = 8           # this strong or more = strong level (reversal allowed)
REVERSAL_NEEDS_STALL = True   # bounce trades only when the 1m push into the level has stopped
SR_RANGE_MIN = 6        # level strength needed for a bounce trade in a ranging market
RECENT_BARS = 10        # 1m bars used to tell whether price came to a level from below or above

# Stars (1-5) = how well the timeframes line up right now (see confluence_score).
# The backtest is shown for information only and does not change the stars.
# Signal engine.
#   "fade"  = learned from the losses: on the 1-minute chart a sharp push that has
#             stretched price away from its average tends to snap back on the next
#             candle. Tested on ~6.6 days of 1m data, rules picked on the first 60%
#             of days and checked on the last 40% (draws left out):
#               trend-following signals 46-48% (why the old signals lost)
#               fade, 4★ (stretch >= 0.4, 3-bar push >= 0.3)       58% / 62%
#               fade, 5★ (stretch >= 0.5, range or with the trend) 58.5% / 62.4%
#   "trend" = the original multi-timeframe trend + support/resistance rules.
SIGNAL_MODE = "mtf"   # "mtf" = user rule (3+ TFs + 1m one way, pullback entry); "fade" = snap-back
FADE_STRETCH = (0.3, 0.4, 0.5)   # price distance from 1m EMA20, in x (average 1H move), for 3★ / 4★ / 5★
FADE_PUSH = (0.2, 0.3)           # move over the last 3 one-minute bars, same units, for 3★ / 4★
FADE_PUSH_BARS = 3
RECORD_AFTER_SECOND = 40         # record a signal only late in the candle (it must still stand near the close)

# Strong-confirmation filter for "trend" mode: only these setups are shown, notified and recorded.
# Tested on 5 days of 1m data (next-candle win rate, draws left out):
#   all 4-5★ signals 46%, reversal 45%, range bounce 49%,
#   trend 4-5★ after a small pullback and close to the 1m EMA20 50%.
STRICT_FILTER = True
STRETCH_ATR = 0.3       # price farther than this x (average 1H move) from the 1m EMA20 = stretched, skip
PULLBACK_BARS = 3       # trend trade only if the last 3 one-minute bars did NOT run the trade's way
SHOW_KINDS = ("trend", "range")   # reversal is hidden (weakest in the test)

PAYOUT = 0.85           # broker payout, used for the break-even win rate shown with the backtest

TIMEFRAMES = HIGHER_TFS + [CONFIRM_TF]
TF_SECONDS = {"1d": 86400, "4h": 14400, "1h": 3600, "15m": 900, "5m": 300, "1m": 60}

# Yahoo interval/range for each download, and cache seconds.
# 4h is built from 1h candles (Yahoo has no 4h interval).
SOURCES = {
    "1d":      {"interval": "1d",  "range": "1y",  "ttl": 600},
    "1h":      {"interval": "60m", "range": "60d", "ttl": 120},
    "15m":     {"interval": "15m", "range": "1mo", "ttl": 60},
    "5m":      {"interval": "5m",  "range": "5d",  "ttl": 30},
    "1m":      {"interval": "1m",  "range": "1d",  "ttl": 8},
    "1m_hist": {"interval": "1m",  "range": "5d",  "ttl": 300},
}
LIVE_SOURCES = ["1d", "1h", "15m", "5m", "1m"]
BACKTEST_TTL = 300
BACKTEST_ENABLED = False   # True = also run the minute-by-minute backtest and send it in the API

# --------------------------------------------------------------------------

SPARK_URL = "https://query1.finance.yahoo.com/v7/finance/spark"
BATCH = 20
RETRY_SECONDS = 20
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
KF = 2 / (EMA_FAST + 1)
KS = 2 / (EMA_SLOW + 1)
OPPOSITE = {"up": "down", "down": "up"}

_cache = {}          # source key -> {"time": t, "data": {pair: (ts[], close[])}}
_cache_lock = threading.Lock()
_fetch_locks = {k: threading.Lock() for k in SOURCES}
_errors = {}
_backtest = {"time": 0, "data": None}
_backtest_lock = threading.Lock()


# ---------------------------------------------------------------- data ----

def _fetch_batch(symbols, interval, rng):
    query = urllib.parse.urlencode({
        "symbols": ",".join(f"{s}=X" for s in symbols),
        "interval": interval,
        "range": rng,
    })
    req = urllib.request.Request(f"{SPARK_URL}?{query}", headers=HEADERS)
    with urllib.request.urlopen(req, timeout=10) as resp:
        payload = json.load(resp)
    out = {}
    for item in (payload.get("spark") or {}).get("result") or []:
        pair = item["symbol"].replace("=X", "")
        resp = (item.get("response") or [{}])[0]
        ts = resp.get("timestamp") or []
        closes = (((resp.get("indicators") or {}).get("quote") or [{}])[0]).get("close") or []
        clean = [(t, c) for t, c in zip(ts, closes) if c is not None]
        out[pair] = ([t for t, _ in clean], [c for _, c in clean])
    return out


# 1-minute candles for the cards (user: the running candle + the 4 before it, 5 at most). Fetched only for
# the pairs on screen, from Yahoo's chart endpoint (it has open/high/low/close). For some pairs
# (EURUSD...) Yahoo gives one tick a minute (open = high = low = close); then the body is built
# from the previous close to this close, without wicks.
CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}=X"
CANDLES = 5   # user: the running candle + the 4 before it (max 5 on a card)
CANDLE_TTL = 8
_candle_cache = {}   # pair -> (fetched_at, {minute: [o, h, l, c]})
_live_range = {}     # pair -> [minute, high, low] of the prices seen in the running minute


def _fetch_candles(pair):
    query = urllib.parse.urlencode({"interval": "1m", "range": "1d"})
    req = urllib.request.Request(f"{CHART_URL.format(pair)}?{query}", headers=HEADERS)
    with urllib.request.urlopen(req, timeout=8) as resp:
        res = json.load(resp)["chart"]["result"][0]
    q = (res.get("indicators") or {}).get("quote", [{}])[0]
    rows = {}
    for t, o, h, l, c in zip(res.get("timestamp") or [], q.get("open", []), q.get("high", []), q.get("low", []), q.get("close", [])):
        if None not in (o, h, l, c):
            rows[int(t) // 60 * 60] = [o, h, l, c]
    return rows


def note_live_price(pair, price, now):
    if price is None:
        return
    cur = int(now) // 60 * 60
    lr = _live_range.get(pair)
    if not lr or lr[0] != cur:
        _live_range[pair] = [cur, price, price]
    else:
        lr[1], lr[2] = max(lr[1], price), min(lr[2], price)


def get_candles(pair, live_price, now):
    if otc_feed.is_otc(pair):
        return _build_candles(pair, otc_feed.ohlc_1m(pair), live_price, now, otc=True)
    hit = _candle_cache.get(pair)
    rows = hit[1] if hit else {}
    if not hit or now - hit[0] > CANDLE_TTL:
        try:
            rows = _fetch_candles(pair)
            _candle_cache[pair] = (now, rows)
        except Exception:
            pass
    return _build_candles(pair, rows, live_price, now)


def _chart_rows(pair):
    """1-minute candles for the Telegram result chart (called on the Telegram thread)."""
    if otc_feed.is_otc(pair):
        return otc_feed.ohlc_1m(pair)
    try:
        rows = _fetch_candles(pair)
    except Exception:
        hit = _candle_cache.get(pair)
        rows = dict(hit[1]) if hit else {}
    for m, v in fast_feed.closes(pair).items():   # live closes fill minutes Yahoo has only one tick for
        r = rows.get(m)
        if not r or r[1] == r[2]:
            rows[m] = [v[0]] * 4
    return rows


tg_notify.rows_for = _chart_rows


def _news_closes(pair):
    """1-minute closes for the news signal result, taken the same way as the trade results: the live
    closes seen in each minute's last seconds (TrueFX) first, Yahoo's closes where there are none.
    Returns the price sources, see _result_sources."""
    return _result_sources(pair, get_source("1m"))
news_view.PAIRS = PAIRS
news_view.compare = lambda *a: compare_closes(*a)
news_view.on_result = tg_notify.news_result


def _build_candles(pair, rows, live_price, now, otc=False):
    cur = int(now) // 60 * 60
    minutes = [cur - 60 * k for k in range(CANDLES - 1, -1, -1)]
    before = [m for m in rows if m < minutes[0]]
    prev = rows[max(before)][3] if before else None
    out = []
    for m in minutes:
        r = rows.get(m)
        if m == cur and otc and r:   # OTC: real open/high/low/close from Quotex
            o, h, l, c = r
        elif m == cur:   # running candle: open = last close, close = live price
            o = prev if prev is not None else (r[0] if r else live_price)
            c = live_price if live_price is not None else (r[3] if r else o)
            if o is None or c is None:
                continue
            h, l = max(o, c), min(o, c)
            if r:
                h, l = max(h, r[1], r[3]), min(l, r[2], r[3])
            lr = _live_range.get(pair)
            if lr and lr[0] == cur:
                h, l = max(h, lr[1]), min(l, lr[2])
        elif r:
            o, h, l, c = r
            if h == l and prev is not None:
                o = prev
                h, l = max(o, c), min(o, c)
        elif prev is not None:
            o = h = l = c = prev      # no tick in that minute
        else:
            continue
        out.append({"t": m, "o": o, "h": h, "l": l, "c": c, "live": m == cur})
        prev = c
    return out


_refreshing = set()


def get_source(key, wait=True):
    """Return {pair: (timestamps, closes)} for one download, using the cache.
    wait=False (page requests): old data is answered at once and refreshed in the background,
    so a slow Yahoo answer never makes the page wait. The background tracker uses wait=True."""
    cfg = SOURCES[key]
    with _cache_lock:
        hit = _cache.get(key)
    if hit and clock.now() - hit["time"] < cfg["ttl"]:
        return hit["data"]
    if not wait and hit and hit["data"]:
        if key not in _refreshing:
            _refreshing.add(key)

            def job():
                try:
                    _refresh_source(key)
                finally:
                    _refreshing.discard(key)
            threading.Thread(target=job, daemon=True).start()
        return hit["data"]
    return _refresh_source(key)


def _refresh_source(key):
    cfg = SOURCES[key]
    with _fetch_locks[key]:
        with _cache_lock:
            hit = _cache.get(key)
        if hit and clock.now() - hit["time"] < cfg["ttl"]:
            return hit["data"]
        try:
            data = {}
            for i in range(0, len(PAIRS), BATCH):
                data.update(_fetch_batch(PAIRS[i:i + BATCH], cfg["interval"], cfg["range"]))
            with _cache_lock:
                _cache[key] = {"time": clock.now(), "data": data}
            _errors.pop(key, None)
            return data
        except Exception as exc:  # keep serving old data if a fetch fails, retry in RETRY_SECONDS
            _errors[key] = str(exc)
            retry_at = clock.now() - cfg["ttl"] + RETRY_SECONDS
            with _cache_lock:
                _cache[key] = {"time": retry_at, "data": hit["data"] if hit else {}}
            return hit["data"] if hit else {}


def to_4h(ts, closes):
    """Build 4-hour candles from 1-hour closes. Timestamps are bucket starts (UTC)."""
    out_ts, out_c = [], []
    for t, c in zip(ts, closes):
        start = t // 14400 * 14400
        if out_ts and out_ts[-1] == start:
            out_c[-1] = c
        else:
            out_ts.append(start)
            out_c.append(c)
    return out_ts, out_c


# ----------------------------------------------------------- indicators ----

def ema_full(values, period):
    """EMA aligned with values; None until there are enough bars."""
    out = [None] * len(values)
    if len(values) < period:
        return out
    k = 2 / (period + 1)
    e = sum(values[:period]) / period
    out[period - 1] = e
    for i in range(period, len(values)):
        e = values[i] * k + e * (1 - k)
        out[i] = e
    return out


def classify(price, fast, slow):
    if price > fast > slow:
        return "up"
    if price < fast < slow:
        return "down"
    return "side"


def move_of(price, fast, fast_before):
    rising = fast > fast_before
    if price > fast and rising:
        return "up"
    if price < fast and not rising:
        return "down"
    return "side"


def trend_of(closes):
    """Live trend of one timeframe (the last close is the live price)."""
    if len(closes) < EMA_SLOW + SLOPE_BARS + 2:
        return {"trend": "na", "move": "na"}
    f, s = ema_full(closes, EMA_FAST), ema_full(closes, EMA_SLOW)
    return {"trend": classify(closes[-1], f[-1], s[-1]),
            "move": move_of(closes[-1], f[-1], f[-1 - SLOPE_BARS])}


def signal_for(tfs):
    """Apply the trend rule to {tf: {"trend", "move"}}."""
    ups = sum(1 for tf in HIGHER_TFS if tfs[tf]["trend"] == "up")
    downs = sum(1 for tf in HIGHER_TFS if tfs[tf]["trend"] == "down")
    if ups >= MIN_AGREE and ups > downs:
        side, agree, against = "up", ups, downs
    elif downs >= MIN_AGREE and downs > ups:
        side, agree, against = "down", downs, ups
    else:
        return {"signal": "wait", "bias": None, "agree": max(ups, downs),
                "against": min(ups, downs), "full": False}
    c = tfs[CONFIRM_TF]
    confirmed = c["trend"] == side or c["move"] == side
    return {"signal": side if confirmed else "wait", "bias": side, "agree": agree,
            "against": against, "full": c["trend"] == side and c["move"] == side}


# ------------------------------------------------- support / resistance ----

class SupportResistance:
    """Levels from swing highs/lows, available for any moment using only swings confirmed by then."""

    def __init__(self, series):
        pivots = []   # (confirm_time, bar_time, price, weight, tf)
        for tf in SR_TFS:
            ts, c = series[tf]
            k, sec, w = SR_PIVOT_BARS[tf], TF_SECONDS[tf], SR_WEIGHT[tf]
            for i in range(k, len(c) - k):
                win = c[i - k:i + k + 1]
                if (c[i] == max(win) and c[i] > c[i - 1]) or (c[i] == min(win) and c[i] < c[i - 1]):
                    pivots.append((ts[i + k] + sec, ts[i], c[i], w, tf))
        pivots.sort()
        self.pivots = pivots
        self.confirm_times = [p[0] for p in pivots]
        h_ts, h_c = series["1h"]
        self.h_ends = [t + 3600 for t in h_ts]
        self.h_prefix = [0.0]
        for a, b in zip(h_c, h_c[1:]):
            self.h_prefix.append(self.h_prefix[-1] + abs(b - a))
        self._memo = {}

    def atr_at(self, when, n=50):
        """Average 1H close-to-close move, using finished 1H candles only."""
        j = bisect.bisect_right(self.h_ends, when) - 1      # last finished 1H candle
        if j < 2:
            return None
        lo = max(0, j - n)
        return (self.h_prefix[j] - self.h_prefix[lo]) / (j - lo)

    def levels_at(self, when):
        atr = self.atr_at(when)
        if not atr:
            return [], None
        n = bisect.bisect_right(self.confirm_times, when)
        pts = sorted(
            (p[2], p[3]) for p in self.pivots[:n]
            if p[1] >= when - SR_LOOKBACK_DAYS[p[4]] * 86400
        )
        tol = SR_ZONE_ATR * atr
        levels, group = [], []
        for price, w in pts + [(float("inf"), 0)]:
            if group and price - group[-1][0] > tol:
                strength = sum(g[1] for g in group)
                if strength >= SR_MIN_STRENGTH:
                    levels.append({
                        "price": sum(g[0] * g[1] for g in group) / strength,
                        "strength": strength,
                        "touches": len(group),
                    })
                group = []
            group.append((price, w))
        return levels, atr

    def levels_for_hour(self, when):
        """Backtest helper: levels known at the start of the hour (cached)."""
        key = when // 3600
        if key not in self._memo:
            self._memo[key] = self.levels_at(key * 3600)
        return self._memo[key]


def level_at_price(levels, atr, price, min_strength=SR_MIN_STRENGTH):
    """Strongest level the price is sitting on, or None."""
    if not atr:
        return None
    near = SR_NEAR_ATR * atr
    hits = [l for l in levels if abs(l["price"] - price) <= near and l["strength"] >= min_strength]
    return max(hits, key=lambda l: l["strength"]) if hits else None


def decide(sig, move1m, price, levels, atr, recent_mean):
    """Trend signal, then the support/resistance check on top of it.

    Trending (3+ timeframes agree): trade with the trend; at a STRONG level
    against the trend, trade the bounce instead (reversal).
    Ranging (no trend): trade the bounce at a support/resistance level.
    """
    out = dict(sig, kind="trend", level=None, nearLevel=False)
    if not sig["bias"]:
        lvl = level_at_price(levels, atr, price, SR_RANGE_MIN)
        if not lvl:
            return out
        from_below = recent_mean < lvl["price"]
        bounce = "down" if from_below else "up"
        out["level"] = dict(lvl, type="resistance" if from_below else "support",
                            strong=lvl["strength"] >= SR_STRONG)
        if REVERSAL_NEEDS_STALL and move1m == OPPOSITE[bounce]:
            out["kind"] = "range-wait"                         # still pushing through the level
        else:
            out["signal"], out["kind"] = bounce, "range"
        return out
    lvl = level_at_price(levels, atr, price)
    if not lvl:
        return out
    lvl = dict(lvl, type="resistance" if sig["bias"] == "up" else "support",
               strong=lvl["strength"] >= SR_STRONG)
    out["level"] = lvl
    if lvl["strong"]:
        if not REVERSAL_NEEDS_STALL or move1m != sig["bias"]:
            out["signal"], out["kind"] = OPPOSITE[sig["bias"]], "reversal"
        else:
            out["signal"], out["kind"] = "wait", "blocked"     # still pushing into a strong level
    else:
        out["nearLevel"] = True                                # weak level: stay with the trend
    return out


def matching_timeframes(side, tfs):
    """How many of 1D/4H/1H/15m/5m + 1m point the same way as the trade (1m: trend or movement)."""
    n = sum(1 for tf in HIGHER_TFS if tfs[tf]["trend"] == side)
    c = tfs[CONFIRM_TF]
    return n + (1 if c["trend"] == side or c.get("move") == side else 0)


REJECTION_ATR = 0.3   # price came back at least this x (average 1H move) from the recent extreme


def confluence_score(d, tfs, price, recent_hi, recent_lo, atr):
    """Stars 1-5 and the reasons behind them.

    Trend: one star per timeframe pointing the trade's way (e.g. UP with
           1D, 4H, 1H, 5m and 1m all up = 5 stars).
    Reversal / range bounce: 1 star, +1 for each confirmation:
           very strong level, 1m movement turned, 1m trend turned,
           rejection from the level, 5m or 15m already pointing the trade's way.
    """
    side = d["signal"]
    if d["kind"] == "trend":
        return max(1, min(5, matching_timeframes(side, tfs))), []
    points = []
    if d["level"]["strength"] >= SR_STRONG * 1.5:
        points.append("very_strong")
    c = tfs[CONFIRM_TF]
    if c.get("move") == side:
        points.append("1m_turn")
    if c["trend"] == side:
        points.append("1m_trend")
    if atr:
        back = (recent_hi - price) if side == "down" else (price - recent_lo)
        if back >= REJECTION_ATR * SR_NEAR_ATR * atr:
            points.append("rejection")
    if tfs["5m"]["trend"] == side or tfs["15m"]["trend"] == side:
        points.append("lower_tf")
    return min(5, 1 + len(points)), points


def fade_signal(closes, atr, bias):
    """Snap-back trade after a sharp, stretched 1m push. None, or the signal with its stars (3-5)."""
    if len(closes) < EMA_FAST + FADE_PUSH_BARS + 1 or not atr:
        return None
    ema = ema_full(closes, EMA_FAST)[-1]
    dist = (closes[-1] - ema) / atr
    push = (closes[-1] - closes[-1 - FADE_PUSH_BARS]) / atr
    if abs(dist) < FADE_STRETCH[0] or abs(push) < FADE_PUSH[0] or (dist > 0) != (push > 0):
        return None
    bet = "down" if dist > 0 else "up"
    context = "range" if not bias else ("with" if bias == bet else "against")
    stars = 3
    if abs(dist) >= FADE_STRETCH[1] and abs(push) >= FADE_PUSH[1]:
        stars = 4
        if abs(dist) >= FADE_STRETCH[2] and context in ("range", "with"):
            stars = 5
    return {"signal": bet, "stars": stars,
            "checks": {"stretch": round(abs(dist), 2), "push": round(abs(push), 2), "context": context}}


def strong_setup(d, closes, atr):
    """Strong confirmation on top of the stars: (ok, checks)."""
    if not STRICT_FILTER:
        return True, {}
    if d["kind"] not in SHOW_KINDS:
        return False, {}
    if d["kind"] == "range":
        return True, {}
    if len(closes) < EMA_FAST + PULLBACK_BARS + 1 or not atr:
        return False, {}
    side = d["signal"]
    ema = ema_full(closes, EMA_FAST)[-1]
    near_avg = abs(closes[-1] - ema) <= STRETCH_ATR * atr
    run = closes[-1] - closes[-1 - PULLBACK_BARS]
    pullback = not (run != 0 and (run > 0) == (side == "up"))
    return near_avg and pullback, {"nearAvg": near_avg, "pullback": pullback}


# -------------------------------------------------------------- backtest ----

class TfHistory:
    """Trend of a higher timeframe at any past moment, using only finished candles + live price."""

    def __init__(self, ts, closes, seconds):
        self.ends = [t + seconds for t in ts]
        self.f = ema_full(closes, EMA_FAST)
        self.s = ema_full(closes, EMA_SLOW)

    def trend_at(self, when, price):
        j = bisect.bisect_right(self.ends, when) - 1
        if j < EMA_SLOW - 1:
            return "na"
        fast = self.f[j] * (1 - KF) + price * KF   # EMA if the forming candle closed at this price
        slow = self.s[j] * (1 - KS) + price * KS
        return classify(price, fast, slow)


def _tally():
    return {"w": 0, "l": 0, "d": 0}


def _pair_tally():
    return {"1m": _tally(), "2m": _tally()}


def _finish(t):
    n = t["w"] + t["l"]
    t["n"] = n
    t["wr"] = (t["w"] / n) if n else None
    return t


KINDS = ["trend", "reversal", "range"]


def backtest_pair(series, sr):
    ts1, c1 = series["1m_hist"]
    res = {k: _pair_tally() for k in KINDS}
    trades = []   # (kind, confluence, outcome 1m, outcome 2m)
    if len(c1) < EMA_SLOW + 10:
        return res, trades
    hist = {tf: TfHistory(*series[tf], TF_SECONDS[tf]) for tf in HIGHER_TFS}
    f1, s1 = ema_full(c1, EMA_FAST), ema_full(c1, EMA_SLOW)
    index_of = {t: i for i, t in enumerate(ts1)}
    prefix = [0.0]
    for c in c1:
        prefix.append(prefix[-1] + c)

    for i in range(max(EMA_SLOW + SLOPE_BARS, RECENT_BARS), len(c1)):
        i1 = index_of.get(ts1[i] + 60)
        i2 = index_of.get(ts1[i] + 120)
        if i1 is None or i2 is None:
            continue
        price, when = c1[i], ts1[i] + 60          # this 1m candle has just closed
        tfs = {tf: {"trend": hist[tf].trend_at(when, price)} for tf in HIGHER_TFS}
        move1m = move_of(price, f1[i], f1[i - SLOPE_BARS])
        tfs[CONFIRM_TF] = {"trend": classify(price, f1[i], s1[i]), "move": move1m}
        sig = signal_for(tfs)
        levels, atr = sr.levels_for_hour(when)
        recent_mean = (prefix[i + 1] - prefix[i + 1 - RECENT_BARS]) / RECENT_BARS
        d = decide(sig, move1m, price, levels, atr, recent_mean)
        if d["signal"] == "wait":
            continue
        sign = 1 if d["signal"] == "up" else -1
        outs = []
        for key, j in (("1m", i1), ("2m", i2)):
            diff = (c1[j] - price) * sign
            o = "w" if diff > 0 else "l" if diff < 0 else "d"
            res[d["kind"]][key][o] += 1
            outs.append(o)
        window = c1[i + 1 - RECENT_BARS:i + 1]
        stars, _ = confluence_score(d, tfs, price, max(window), min(window), atr)
        trades.append((d["kind"], stars, outs[0], outs[1]))
    for kind in res.values():
        _finish(kind["1m"])
        _finish(kind["2m"])
    return res, trades


def _with_live(ts, closes, sec, price, now):
    """The running candle of one timeframe with its close set to the live price (new lists)."""
    if not ts:
        return ts, closes
    cur = int(now) // sec * sec
    if ts[-1] >= cur or now - ts[-1] < sec:          # Yahoo's last bar is the running one
        return ts, closes[:-1] + [price]
    if sec <= 900 and ts[-1] >= cur - sec:           # running bar not in Yahoo's data yet
        return ts + [cur], closes + [price]
    return ts, closes


LIVE_MAX_AGE = 10   # seconds: a live price older than this is not used (and the pair is not locked)


def build_pair_series(src, pair, live=False):
    series = {k: src[k].get(pair, ([], [])) for k in src}
    lv = fast_feed.live(pair, LIVE_MAX_AGE) if live else None
    if lv:
        now = clock.now()
        for k in list(series):
            if k in TF_SECONDS:
                series[k] = _with_live(*series[k], TF_SECONDS[k], lv[0], now)
    series["4h"] = to_4h(*series["1h"])
    return series


def get_backtest():
    with _backtest_lock:
        if _backtest["data"] and clock.now() - _backtest["time"] < BACKTEST_TTL:
            return _backtest["data"]
        src = {k: get_source(k) for k in ["1d", "1h", "15m", "5m", "1m_hist"]}
        per_pair = {}
        by_conf = {c: _pair_tally() for c in range(1, 6)}    # trend signals by confluence
        by_kind = {k: _pair_tally() for k in KINDS}           # every pair together
        for pair in PAIRS:
            series = build_pair_series(src, pair)
            stats, trades = backtest_pair(series, SupportResistance(series))
            per_pair[pair] = stats
            for kind, conf, o1, o2 in trades:
                for bucket in ([by_conf[conf]] if kind == "trend" else []) + [by_kind[kind]]:
                    bucket["1m"][o1] += 1
                    bucket["2m"][o2] += 1
        for t in list(by_conf.values()) + list(by_kind.values()):
            _finish(t["1m"])
            _finish(t["2m"])
        longest = max((src["1m_hist"][p][0] for p in PAIRS if src["1m_hist"].get(p)), key=len, default=[])
        days = round((longest[-1] - longest[0]) / 86400, 1) if len(longest) > 1 else 0
        data = {"perPair": per_pair, "byConfluence": by_conf, "byKind": by_kind, "days": days}
        if any(s["trend"]["1m"]["n"] for s in per_pair.values()):
            _backtest.update(time=clock.now(), data=data)
        return data


# ------------------------------------------------------------------ live ----

# Show at most MAX_SIGNALS signals: the strongest ones. Strength = (stretch + push) / 2
# in ATR. Test on 6.6 days of 1m data (train / test win %, draws excluded):
#   score 0.4-0.6: 56.9 / 60.6   0.6-0.9: 57.8 / 62.5   0.9-1.5: 59.6 / 63.8   1.5+: 62.4 / 75.3
# so a bigger score wins more often. One currency may appear at most MAX_PER_CURRENCY
# times, because EURUSD-down + GBPUSD-down + AUDUSD-down is really one USD bet.
# 2026-12-21 the user asked for ONE best signal per minute. Same data, top-1 per minute
# (train / test win %, signals per day, longest losing run):
#   no floor 64.4 / 67.3   score>=1.2 65.0 / 71.3   score>=1.5 67.7 / 73.0 (run 5 / 3)   score>=2.0 73.3 / 71.1
# 1.5 fired only 5 times in 24h live, so the user saw nothing. score>=1.2: 65.0 / 71.3 (run 6 / 4),
# ~5-9 signals an hour in the London/NY hours. Not 100% — nothing is.
MAX_SIGNALS = 4   # user: the best 4 at most
MAX_PER_CURRENCY = 2
MIN_SCORE = 1.2   # (old single floor, kept for reference; FAMILY_FLOOR is used now)

# 2026-12-21 the user: signal when the multi-timeframe trend points one way (trade with it) or,
# in a ranging market, at support/resistance; show only setups that win 60%+.
# Every setup is a sharp 1m move that is bet to snap back; the family says what the bigger
# picture is. Top-1 per minute, train / test win %, signals an hour (last 3h):
#   trend   (3+ of 1D/4H/1H/15m/5m point the trade's way, 1m pulled back)  score>=0.5: 62.3 / 61.2, ~10/h
#   range   (no trend)                                                      score>=0.8: 64.3 / 66.6, ~9/h
#   rangeSR (no trend, at a support/resistance level)                       score>=0.8: 61.7 / 60.8
#   trend4  (all of 4H/1H/15m/5m aligned)  59.0 / 50.7  -> hidden (below 60%)
#   against (pullback against the trend)   hidden: the user wants trend-way or range trades
FAMILY_FLOOR = {"trend": 0.5, "range": 0.8, "rangeSR": 0.8}   # (fade-5, replaced by WIN_TABLE)

# fade-6 (user: show a signal only if its win rate is 60%+, and only the best 2).
# Win % of every single setup by family and strength (score), all 6.6 days of Yahoo 1m data,
# lightly smoothed. (score lower bound, win %):
#   range   0.25-0.4 57.4  0.4-0.5 58.5  0.5-0.8 60.8  0.8-1.0 63.7  1.0-1.2 60.6  1.2+ 63.9
#   trend   0.25-1.0 56-61 (noisy, ~58)  1.0-1.2 60.4  1.2+ 63.2
#   rangeSR 0.25-0.65 ~56  0.65-1.0 ~59  1.0+ ~66 (few)
#   trend4  every bucket 48-58 -> never 60%
# Per pair the samples are too small (~30) to trust, so the table is per family, not per pair.
WIN_TABLE = {
    "range":   [(0.25, 57), (0.4, 58), (0.5, 61), (0.8, 63), (1.2, 64)],
    "trend":   [(0.25, 58), (1.0, 60), (1.2, 63)],
    "rangeSR": [(0.25, 56), (0.65, 59), (1.0, 65)],
    "trend4":  [(0.25, 55)],
}
MIN_WIN = 60


def est_win(fam, score):
    pct = None
    for lo, p in WIN_TABLE.get(fam, []):
        if score >= lo:
            pct = p
    return pct
FAMILY_SR_ATR = 0.3


# fade-7 / mtf-1 (user, firmly): signal only when at least 3 of 1D/4H/1H/15m/5m AND the 1m trend
# point the same way; trade that way on the next 1m candle; show the best 4.
# Test (6.6 days, train / test, break-even 54.1%):
#   the rule alone (enter any minute)                       45.6 / 45.4  -> loses
#   + price within 0.1 ATR of the 1m EMA20 and the last
#     1m candle pulled back >= 0.1 ATR against the trend    56.0 / 58.8  (~15 a hour)  <- used
MTF_NEAR_EMA = 0.1
MTF_DIP = 0.1


def mtf_signal(closes, atr, tfs, sig):
    side = sig["bias"]
    if not side or not atr or len(closes) < EMA_SLOW + 2 or tfs["1m"]["trend"] != side:
        return None
    g = 1 if side == "up" else -1
    ema = ema_full(closes, EMA_FAST)[-1]
    near = (closes[-1] - ema) / atr * g
    dip = -(closes[-1] - closes[-2]) / atr * g
    if not (0 <= near < MTF_NEAR_EMA and dip >= MTF_DIP):
        return None
    return {"signal": side, "stars": 5 if sig["agree"] >= 4 else 4,
            "checks": {"agree": sig["agree"], "near": round(near, 3), "dip": round(dip, 3)},
            "score": round(sig["agree"] + min(dip, 1.0), 3)}


# mtf+bb-1 (user, 2026-12-22): Claude's 3 Bollinger logics run next to the user's rule, and when all
# of them agree the signal is a SUPER signal (fire card + a sound that always plays).
# Test: 4 weeks of Yahoo 1m data, 28 pairs, train 18 days / test 3 days, UTC 21-23 (rollover) left out.
# Win with 1 MTG step, train / test, signals a day in the test:
#   bb1  price outside the 3.25-sigma Bollinger band (20), trade back             80.8 / 87.3   ~37
#   bb2  outside the 3-sigma band and RSI(3) >= 90 (<= 10), trade back            80.9 / 84.9   ~86
#   bb3  outside 2.5 sigma, RSI(3) >= 85, price >= 0.2 ATR past EMA20, back       78.9 / 81.6   ~590
#   all 3 agree = SUPER                                                          80.7 / 90.2   ~27
#   user rule (mtf)                                                              77.9 / 80.8   ~405
# The user rule (pullback to EMA20 with the trend) and the Bollinger logics (price stretched far
# from the mean, trade back) never fired on the same pair and minute the same way (0 in 4 weeks),
# so SUPER = all 3 Bollinger logics agree. If the user rule and a Bollinger logic disagree: no signal.
BB_N = 20
BB_ROLLOVER_UTC = (21, 22, 23)   # real market only: thin, jumpy prices around the daily rollover
LOGIC_TIER = {"super": 5, "bb1": 4, "bb2": 3, "mtf": 2, "bb3": 1}   # lock priority (best test MTG first)


def rsi_last(closes, n=3):
    """Wilder RSI of the last close (the warm-up of 100 bars is plenty for n=3)."""
    x = closes[-100:]
    if len(x) < n + 2:
        return 50.0
    diffs = [b - a for a, b in zip(x, x[1:])]
    au = sum(max(d, 0) for d in diffs[:n]) / n
    ad = sum(max(-d, 0) for d in diffs[:n]) / n
    for d in diffs[n:]:
        au = (au * (n - 1) + max(d, 0)) / n
        ad = (ad * (n - 1) + max(-d, 0)) / n
    return 100.0 if ad == 0 else 100 - 100 / (1 + au / ad)


def bb_signals(closes, atr):
    """The 3 Bollinger logics on 1m closes (last close = live price). {} when nothing fires."""
    if not atr or len(closes) < EMA_SLOW + 2:
        return {}
    w = closes[-BB_N:]
    mean = sum(w) / BB_N
    std = (sum((v - mean) ** 2 for v in w) / BB_N) ** 0.5
    if std <= 0:
        return {}
    z = (closes[-1] - mean) / std
    r3 = rsi_last(closes)
    stretch = (closes[-1] - ema_full(closes, EMA_FAST)[-1]) / atr
    g = 1 if z > 0 else -1
    hot = (r3 - 50) * g            # RSI pushed the same way as the band break
    fired = {
        "bb1": abs(z) >= 3.25,
        "bb2": abs(z) >= 3 and hot >= 40,
        "bb3": abs(z) >= 2.5 and hot >= 35 and stretch * g >= 0.2,
    }
    names = [k for k, v in fired.items() if v]
    if not names:
        return {}
    return {"signal": "down" if g > 0 else "up", "logics": names,
            "z": round(z, 2), "rsi3": round(r3, 1), "stretch": round(stretch, 3)}


def fade_family(bet, tfs, bias, price, levels, atr):
    t4 = [tfs[tf]["trend"] for tf in ("4h", "1h", "15m", "5m")]
    if t4[0] == bet and all(t == bet for t in t4):
        return "trend4"
    if bias == bet:
        return "trend"
    if bias:
        return "against"
    side = [l["price"] for l in levels if (l["price"] <= price if bet == "up" else l["price"] >= price)]
    near = bool(side) and min(abs(price - x) for x in side) <= FAMILY_SR_ATR * atr
    return "rangeSR" if near else "range"


def pick_strongest(rows):
    # mtf mode: score = logic tier * 10 + strength, so SUPER > bb1 > bb2 > user rule > bb3
    order = (lambda r: (r["score"],)) if SIGNAL_MODE == "mtf" else (
        lambda r: (r["checks"].get("winPct") or 0, r["stars"], r["score"]))
    cands = sorted((r for r in rows if r["strong"] and r["signal"] in ("up", "down")), key=order, reverse=True)
    used, picked = {}, []
    for r in rows:
        if r["strong"] and r not in cands:
            r["strong"] = False   # below the strength floor -> hidden, not recorded
    for r in cands:
        cur = (r["pair"][:3], r["pair"][3:6])
        if len(picked) < MAX_SIGNALS and all(used.get(c, 0) < MAX_PER_CURRENCY for c in cur):
            picked.append(r)
            for c in cur:
                used[c] = used.get(c, 0) + 1
        else:
            r["strong"] = False   # weaker or a duplicate bet -> hidden, not recorded
    for i, r in enumerate(picked, 1):
        r["rank"] = i

def analyse(fresh=True):
    with ThreadPoolExecutor(max_workers=len(LIVE_SOURCES)) as pool:
        results = dict(zip(LIVE_SOURCES, pool.map(lambda k: get_source(k, wait=fresh), LIVE_SOURCES)))
    bt = get_backtest() if BACKTEST_ENABLED else {"perPair": {}, "byConfluence": {}, "byKind": {}, "days": 0}

    now = clock.now()
    rows = []
    # Real market (Yahoo) and, when it is switched on, Quotex OTC: the same rule runs on both.
    markets = [(pair, build_pair_series(results, pair, live=True), "real") for pair in PAIRS]
    markets += [(pair, otc_feed.series(pair), "otc") for pair in otc_feed.pairs()]
    for pair, series, market in markets:
        if not series["1m"][1] and not series["5m"][1]:
            continue
        tfs = {tf: trend_of(series[tf][1]) for tf in TIMEFRAMES}
        sig = signal_for(tfs)

        price_ts, price_c = series["1m"] if series["1m"][1] else series["5m"]
        day_c = series["1d"][1]
        price = price_c[-1] if price_c else None
        note_live_price(pair, price, now)
        prev_day = day_c[-2] if len(day_c) >= 2 else None
        stale = (now - price_ts[-1] > 600) if price_ts else True
        lv = fast_feed.live(pair) if market == "real" else None
        age = lv[1] if lv else (now - price_ts[-1] if price_ts else 9999)   # seconds since the price was current

        sr = SupportResistance(series)
        levels, atr = sr.levels_at(now)
        recent = price_c[-RECENT_BARS:]
        d = decide(sig, tfs[CONFIRM_TF]["move"], price, levels, atr, sum(recent) / len(recent)) if price else dict(
            sig, kind="trend", level=None, nearLevel=False)

        pair_hist = (bt["perPair"].get(pair) or {}) if market == "real" else {}
        active = d["signal"] in ("up", "down")
        stars, points = confluence_score(d, tfs, price, max(recent), min(recent), atr) if active else (0, [])
        match = matching_timeframes(d["signal"], tfs) if active else 0
        strong, checks = strong_setup(d, price_c, atr) if active else (False, {})
        mscore = 0
        if SIGNAL_MODE == "mtf":
            m = mtf_signal(price_c, atr, tfs, sig) if price else None
            d = dict(d, signal=m["signal"] if m else "wait", kind="mtf")
            stars, points, checks = (m["stars"], [], dict(m["checks"], logics=["mtf"])) if m else (0, [], {})
            strong, match = bool(m), 0
            mscore = LOGIC_TIER["mtf"] * 10 + m["score"] if m else 0
            use_bb = price and (market == "otc" or time.gmtime(now).tm_hour not in BB_ROLLOVER_UTC)
            bb = bb_signals(price_c, atr) if use_bb else {}
            if bb and bb["logics"] == ["bb3"] and not (m and m["signal"] == bb["signal"]):
                bb = {}   # user (2026-12-22): BB-3 alone loses too often; it needs BB-1, BB-2 or the user rule too
            if bb and m and m["signal"] != bb["signal"]:
                d = dict(d, signal="wait")          # the user rule and a Bollinger logic disagree: skip
                stars, checks, strong, mscore = 0, {}, False, 0
            elif bb:
                sup = len(bb["logics"]) == 3
                kind = "super" if sup else "mtf" if bb["logics"] == ["bb3"] else bb["logics"][0]   # bb3 + user rule
                d = dict(d, signal=bb["signal"], kind=kind)
                stars = 5 if sup or kind in ("bb1", "bb2") else max(stars, 4)
                checks = dict(checks, z=bb["z"], rsi3=bb["rsi3"], stretch=bb["stretch"],
                              logics=(["mtf"] if m else []) + bb["logics"], super=sup)
                strong = True
                mscore = LOGIC_TIER[kind] * 10 + min(abs(bb["z"]), 9.9)
        if SIGNAL_MODE == "fade":
            f = fade_signal(price_c, atr, sig["bias"]) if price else None
            d = dict(d, signal=f["signal"] if f else "wait", kind="fade")
            stars, points, checks, strong, match = 0, [], {}, False, 0
            if f:
                fam = fade_family(f["signal"], tfs, sig["bias"], price, levels, atr)
                checks = dict(f["checks"], context=fam)
                score = (checks["stretch"] + checks["push"]) / 2
                win = est_win(fam, score)
                checks["winPct"] = win
                strong = win is not None and win >= MIN_WIN
                stars = (5 if win >= 63 else 4) if strong else 3
        kind_hist = pair_hist.get(d["kind"]) if active else None

        above = [l for l in levels if price and l["price"] > price]
        below = [l for l in levels if price and l["price"] <= price]
        nearest = lambda ls: min(ls, key=lambda l: abs(l["price"] - price)) if ls else None
        rows.append({
            "pair": pair,
            "market": market,
            "price": price,
            "changePct": ((price - prev_day) / prev_day * 100) if price and prev_day else None,
            "updated": price_ts[-1] if price_ts else None,
            "age": round(age, 1),
            "priceSrc": lv[2] if lv else ("quotex" if market == "otc" else "yahoo-1m"),
            "stale": stale,
            "timeframes": {tf: tfs[tf]["trend"] for tf in TIMEFRAMES},
            "confirmMove": tfs[CONFIRM_TF]["move"],
            "signal": "wait" if stale else d["signal"],
            "kind": d["kind"],            # trend / reversal / blocked
            "bias": sig["bias"],          # direction of the higher timeframes
            "agree": sig["agree"],
            "against": sig["against"],
            "fullConfirm": sig["full"],
            "level": d["level"],          # the level price is sitting on, if any
            "nearLevel": d["nearLevel"],
            "resistance": nearest(above),
            "support": nearest(below),
            "stars": 0 if stale else stars,
            "strong": strong and not stale,   # passes the strong-confirmation filter -> shown
            "checks": checks,
            "match": match,               # timeframes (of 6) pointing the trade's way
            "confirmations": points,      # reversal / range: which confirmations gave stars
            "kindHist": kind_hist,        # past win rate of this kind of signal on this pair (info only)
            "hist": pair_hist,
            "spark": price_c[-60:],
            "score": round((checks.get("stretch", 0) + checks.get("push", 0)) / 2, 3) if SIGNAL_MODE == "fade" else mscore,
            "rank": None,
        })

    for r in rows:   # user: only pairs whose LIVE market is open on Quotex (no OTC)
        if r["strong"] and not quotex_live(r["pair"]):
            r["strong"] = False
    pick_strongest(rows)
    return {
        "serverTime": now,
        "higherTfs": HIGHER_TFS,
        "confirmTf": CONFIRM_TF,
        "minAgree": MIN_AGREE,
        "timeframes": TIMEFRAMES,
        "ema": [EMA_FAST, EMA_SLOW],
        "breakeven": 1 / (1 + PAYOUT),
        "payout": PAYOUT,
        "srStrong": SR_STRONG,
        "backtest": {"days": bt["days"], "byConfluence": bt["byConfluence"], "byKind": bt["byKind"]},
        "errors": dict(_errors),
        "otc": otc_feed.status(),
        "feed": fast_feed.status(),
        "clock": clock.status(),
        "pairs": rows,
    }


# --------------------------------------------------------------- results ----
# Live record of every signal the page shows (4★/5★): it is saved when it first
# appears, entered at the open of the NEXT 1m candle, and checked when that
# candle (1-minute expiry) and the one after it (2-minute expiry) have closed.
# Entry price = close of the candle the signal appeared in (= next candle's open).
# Prices come from Yahoo, so a broker's own feed can differ by a few points.

RESULT_MIN_STARS = 4
# ml-7 (user, 2026-12-28): the site and Telegram get the signal at second 50-55 of the running candle, for the
# NEXT candle: Quotex prices when a pair has them, else Yahoo's. The extension and the app get their own
# signals (rule EXT_RULE) right after the candle closes, from Quotex prices only.
LOCK_FROM, LOCK_TO = 50, 55
LOCK_MAX = 2                  # (ml-1) user (2026-12-22): at most 2 signals a minute IN ALL, the strongest first
# ml-6 (user, 2026-12-24): the six models decide right after the candle closes ("ক্যান্ডেল ক্লোজ এর পরে সিদ্ধান্ত
# নিবা"), for the candle that has just started. All signals of the minute are shown, best model first
# (100-130 a day wanted); Telegram still gets only the best one of each minute. SIX_MAX_PER_MIN caps it.
SIX_FROM, SIX_TO = 1.5, 12    # seconds after the close when the six models may run (candle's last ticks in)
SHOW_OTC = False              # user (2026-12-22): no Quotex OTC signals, only Quotex's LIVE market
# Pairs Quotex usually offers as a LIVE (non-OTC) market. NZD pairs are left out: on Quotex they
# are mostly OTC only (user saw NZDCHF only as OTC). Change it with the env var QUOTEX_LIVE_PAIRS.
# When the Quotex login is set (QUOTEX_EMAIL / QUOTEX_PASSWORD), Quotex itself is asked every 5
# minutes whether each pair's LIVE market is open, and that answer wins over this list.
QUOTEX_LIVE_DEFAULT = [
    "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "EURGBP", "EURJPY", "GBPJPY",
    "AUDJPY", "EURAUD", "EURCAD", "EURCHF", "GBPAUD", "GBPCAD", "GBPCHF", "AUDCAD", "AUDCHF",
    "CADJPY", "CHFJPY", "CADCHF",
]
QUOTEX_LIVE_PAIRS = [p.strip().upper() for p in os.environ.get("QUOTEX_LIVE_PAIRS", "").split(",") if p.strip()] \
    or QUOTEX_LIVE_DEFAULT


def quotex_live(pair):
    """May a signal be given on this pair? Only where Quotex's LIVE (non-OTC) market is open."""
    if otc_feed.is_otc(pair):
        return SHOW_OTC
    asked = otc_feed.real_open(pair)          # None when not logged in to Quotex
    return asked if asked is not None else pair in QUOTEX_LIVE_PAIRS
# ml-1 (user, 2026-12-23): the machine-learning signal replaces the user's MTF + Bollinger rules (those are in
# git tag backup1). Results are shown for the current rule only; older ones stay in the file.
RULE_VERSION = "ml-7"   # ml-7 (user, 2026-12-28): the six models at second 50; older results stay in the file
EXT_RULE = "ml-7x"      # the extension / app signals at the close: judged like the others, not shown on the site
RESULTS_FILE = Path(__file__).parent / "data" / "results.json"
RESULTS_KEEP = 2000
TRACK_EVERY = 20             # seconds between background checks (also runs with no browser open)
VOID_AFTER = 20 * 60         # no price data this long after entry (market closed) -> void
BD_OFFSET = 6 * 3600         # Bangladesh time, for "today"
# Signal hours (user, 2026-12-22): only the London + New York part of the day, 2 PM to 12 midnight
# Bangladesh time, Monday to Friday. No signals in the Sydney/Tokyo hours or on Saturday/Sunday.
SIGNAL_FROM_H = 14
SIGNAL_TO_H = int(os.environ.get("SIGNAL_TO_H", "24"))   # 25 = until 1 AM (user, 2026-12-24: testing till 1 AM)
SIGNAL_DAYS = (0, 1, 2, 3, 4)   # Mon..Fri (Python weekday, Bangladesh date)


def _bd_day(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts + BD_OFFSET))


def signal_hours_open(ts):
    """May a trade start at this moment? (Bangladesh time, Mon-Fri, 14:00-24:00, not a day when
    London and New York are both on bank holiday on Forex Factory - user)"""
    t = time.gmtime(ts + BD_OFFSET)
    if t.tm_hour < SIGNAL_TO_H - 24:          # after midnight: still the evening session of the day before
        return (time.gmtime(ts + BD_OFFSET - 86400).tm_wday in SIGNAL_DAYS
                and not ff_calendar.off(_bd_day(ts - 86400)))
    return (t.tm_wday in SIGNAL_DAYS and SIGNAL_FROM_H <= t.tm_hour < SIGNAL_TO_H
            and not ff_calendar.off(_bd_day(ts)))


def signal_hours(now):
    """Open now?, today's holiday (if any), and when the next signal window starts (unix time)."""
    day0 = int(now + BD_OFFSET) // 86400 * 86400 - BD_OFFSET   # Bangladesh midnight today, as unix time
    nxt = None
    for d in range(15):
        start = day0 + d * 86400 + SIGNAL_FROM_H * 3600
        if start > now and signal_hours_open(start):
            nxt = start
            break
    return {"open": signal_hours_open(now), "from": SIGNAL_FROM_H, "to": SIGNAL_TO_H,
            "days": list(SIGNAL_DAYS), "nextOpen": nxt, "holiday": ff_calendar.off(_bd_day(now))}

_trades = []
_active = {}                 # pair -> (signal, kind) currently shown
_trades_lock = threading.Lock()


def _load_trades():
    try:
        _trades.extend(json.loads(RESULTS_FILE.read_text(encoding="utf-8")))
    except (FileNotFoundError, ValueError):
        pass


def _save_trades():
    RESULTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = RESULTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_trades[-RESULTS_KEEP:], ensure_ascii=False), encoding="utf-8")
    tmp.replace(RESULTS_FILE)


def _market(pair):
    return "otc" if otc_feed.is_otc(pair) else "real"


def _close_at(minutes, minute):
    """Close of the 1m candle starting at `minute` (or the last close before it)."""
    if minute in minutes:
        return minutes[minute]
    before = [m for m in minutes if m <= minute]
    return minutes[max(before)] if before else None


def _outcome(direction, entry, close):
    if close == entry:
        return "draw"
    return "win" if (close > entry) == (direction == "up") else "loss"


EXACT_SOURCES = ("quotex", "truefx", "kraken", "otc")   # 5-decimal prices seen live: two equal closes are a real DRAW


def _result_sources(pair, src):
    """Price sources for a result, best first: [(name, {minute: close})]. The live feeds' own closes
    (TrueFX raw, then Kraken: 5 decimals, known 1 second after the candle closes) come first, so when
    one feed is stuck the next one decides; Yahoo (4 decimals) last."""
    if otc_feed.is_otc(pair):
        ts, cl = otc_feed.closes_for_results(pair)
        bars = {int(stamp) // 60 * 60: c for stamp, c in zip(ts, cl)}
        if bars:                      # the last stamp only says how far the data reaches
            del bars[max(bars)]
        return [("otc", bars)]
    out = fast_feed.source_closes(pair)   # each feed's own closes: TrueFX, Kraken (backup), Yahoo spark
    ts, cl = src.get(pair, ([], []))
    bars = {int(stamp) // 60 * 60: c for stamp, c in zip(ts, cl)}
    if bars:                          # a Yahoo bar is final only once a later bar exists
        del bars[max(bars)]
    qx = [("quotex", ml_live.closes(pair))] if ml_live else []   # Quotex's own price first: what is traded
    return qx + [(k, out[k]) for k in ("truefx", "kraken", "yahoo") if out.get(k)] + [("yahoo-1m", bars)]


def compare_closes(sources, a, b, direction):
    """(result, price at a, price at b) from the first source that has BOTH minutes, so the two prices
    are always compared like with like; None while no source has both: the result waits (user,
    2026-12-23: no WIN / LOSS / MTG until the prices can be compared). Equal prices are a DRAW only on
    an exact (5-decimal, live) source; on Yahoo's 4-decimal or frozen feed they wait for a better one."""
    draw = None
    for name, closes in sources:
        if a in closes and b in closes:
            x, y = closes[a], closes[b]
            if x == y:                # a feed can stand still: another live feed that moved decides
                if name in EXACT_SOURCES and draw is None:
                    draw = ("draw", x, y)
                continue
            return _outcome(direction, x, y), x, y
    return draw


_six_done = set()   # entry minutes the six models already ran for


def _six_picks(now):
    """Second 1.5-12 of each minute: the six models read the candle that has just closed and give the
    signals for the candle now running (entry = this minute). Signal hours only (user); none from 15 min
    before to 15 min after red news, on the site too: then only the news signal shows (user, 2026-12-23).
    Returns (entry minute, [signals] or None)."""
    entry = int(now) // 60 * 60
    if not (ml_six and ml_live and SIX_FROM <= now % 60 < SIX_TO) or entry in _six_done:
        return entry, None
    _six_done.add(entry)
    for old in [m for m in _six_done if m < entry - 3600]:
        _six_done.discard(old)
    if not (signal_hours_open(entry) and not tg_notify.news_block(entry) and ml_live.available()
            and ml_six.available()):
        return entry, None
    return entry, ml_six.pick(entry - 60, {p for p in ml_live.PAIRS if quotex_live(p)})


YAHOO_SIGNALS = os.environ.get("YAHOO_SIGNALS", "0") == "1"   # 3 stars: off (user, 2026-12-28: no 3-star signal anywhere)
QUOTEX_GONE = 6       # seconds without a Quotex tick of any pair = nobody is sending
_early_done = set()   # entry minutes the signal at second 50 was already worked out for


def _early_picks(now):
    """Second 50-55 (user, 2026-12-28): the six models read the RUNNING candle and give the signals for the
    next one. While even one browser (or our login) sends Quotex prices, only those are used; once it has gone
    offline there is no signal, or with YAHOO_SIGNALS=1 one from Yahoo's prices (3 stars). Returns (entry minute, [signals] or None)."""
    minute = int(now) // 60 * 60
    entry = minute + 60
    if not (ml_six and ml_live and LOCK_FROM <= now % 60 < LOCK_TO) or entry in _early_done:
        return entry, None
    _early_done.add(entry)
    for old in [m for m in _early_done if m < entry - 3600]:
        _early_done.discard(old)
    if not (signal_hours_open(entry) and not tg_notify.news_block(entry) and ml_six.available()):
        return entry, None
    live = {p for p in ml_live.PAIRS if quotex_live(p)}
    quotex = set(ml_six.ready_pairs(entry, live)) if ml_live.available() else set()
    if quotex and time.time() - max(ml_live._seen.values()) > QUOTEX_GONE:
        quotex = set()                      # the last browser has just left: its running candles are old
    picks = ml_six.pick(minute, quotex) if quotex else []
    yahoo = ml_six.yahoo_early(minute, now, live) if YAHOO_SIGNALS and not quotex else {}
    if yahoo:
        picks += ml_six.pick(minute, set(yahoo), feed="yahoo", live=yahoo)
    late = clock.now() - minute
    if picks and late > LOCK_TO + 0.5:      # user: between second 50 and 55, not later
        print(f"six: {len(picks)} signals ready at second {late:.1f}, too late, dropped", flush=True)
        return entry, None
    picks.sort(key=lambda g: (g.get("feed") == "yahoo", g["rank"], -g["conf"]))   # Quotex prices first
    return entry, picks


_ext = {"minute": None}   # last closed candle the extension / app signals were worked out for


def _new_trade(g, entry, rule):
    pair, yahoo = g["pair"], g.get("feed") == "yahoo"
    return {
        "id": f"{pair}-{entry}" + ("-x" if rule == EXT_RULE else ""), "rule": rule, "market": "real", "pair": pair,
        "dir": g["dir"], "kind": "ml", "stars": 3 if yahoo else 5, "super": False,
        "checks": {"ml": g["conf"], "best": g["best"], "models": g["models"]},
        "feed": g.get("feed", "quotex"),
        "signalAt": clock.now(),
        "signalPrice": yahoo_bars.price(pair) if yahoo else ml_live.price(pair),
        "entryTime": entry, "entryPrice": None,
        "r1": "pending", "r1Price": None, "r2": "pending", "r2Price": None,
    }


def _add_picks(picks, entry, rule):
    """Record the signals of one minute (call with _trades_lock held). True when something was added."""
    have = {t["pair"] for t in _trades if t.get("rule") == rule and t["entryTime"] == entry}
    new = [g for g in picks or [] if g["pair"] not in have]
    # no pair has Quotex prices now: the extension shows the site's Yahoo signals instead of nothing (fixed
    # here, once, so a signal it has shown stays in /api/ext until its result is known)
    lend = rule == RULE_VERSION and all(g.get("feed") == "yahoo" for g in new)
    for g in new:
        t = _new_trade(g, entry, rule)
        if lend:
            t["ext"] = True
        _trades.append(t)
        if rule == RULE_VERSION:   # the channel gets one a minute: the best model's (rank 0 = ML4), then the surest
            tg_notify.signal(t, (10 - g["rank"]) * 1000 + round(1000 * g["conf"]) - (100000 if t["feed"] == "yahoo" else 0))
        print(f"{rule} {t['feed']}: {t['pair']} {t['dir'].upper()} {g['best']} {g['models']} conf={g['conf']} at :{t['signalAt'] % 60:04.1f}",
              flush=True)
    if new and rule == RULE_VERSION:
        tg_notify.flush(entry)
    return bool(new)


def early_signals():
    """The site / Telegram signals of second 50-55, on their own so that nothing slower runs before them."""
    entry, picks = _early_picks(clock.now())
    if picks:
        with _trades_lock:
            if _add_picks(picks, entry, RULE_VERSION):
                _save_trades()


def record_and_resolve(data):
    now = data["serverTime"]
    news = ff_calendar.news(now, 3 * 3600)
    tg_notify._news = list(news)          # the news gate below (tick() keeps it fresh too)
    src = get_source("1m")
    changed = False
    ext_entry, ext_picks = _six_picks(now)   # the models run outside the lock: they take a few seconds
    if SIX_FROM <= now % 60 < SIX_TO:
        _ext["minute"] = ext_entry - 60
    with _trades_lock:
        # A signal stays on screen for the whole trade minute, then leaves and its result shows (user, 2026-12-21).
        changed |= _add_picks(ext_picks, ext_entry, EXT_RULE)

        for t in _trades:
            if t["r2"] != "pending":
                continue
            e = t["entryTime"]
            if now < e + 60:
                continue
            sources = _result_sources(t["pair"], src)
            if t["entryPrice"] is None:       # shown while the trade runs; replaced by the compared price
                for _name, closes in sources:
                    if e - 60 in closes:
                        t["entryPrice"] = closes[e - 60]
                        changed = True
                        break
            if t["r1"] == "pending":          # trade candle: entry = close of e-60, result = close of e
                got = compare_closes(sources, e - 60, e, t["dir"])
                if got:
                    t["r1"], t["entryPrice"], t["r1Price"] = got
                    changed = True
            if t["r1"] == "loss" and t["r2"] == "pending" and now >= e + 120:   # MTG candle: close of e vs e+60
                got = compare_closes(sources, e, e + 60, t["dir"])
                if got:
                    t["r2"], t["mtgEntry"], t["r2Price"] = got
                    changed = True
            elif t["r1"] in ("win", "draw") and t["r2"] == "pending":
                t["r2"] = "skip"              # no MTG after a win
                changed = True
            if t["r2"] == "pending" and now - e > VOID_AFTER:
                for res in ("r1", "r2"):
                    if t[res] == "pending":
                        t[res] = "void"
                changed = True
        if changed:
            if tg_notify.enabled:
                for t in _trades[-20:]:
                    if t.get("rule") != RULE_VERSION:
                        continue
                    final = _final(t)
                    if final == "mtgPending":
                        tg_notify.mtg(t)
                    elif final in tg_notify.RESULT_TEXT:
                        tg_notify.result(t, final)
            del _trades[:-RESULTS_KEEP]
            _save_trades()
        # Telegram: news warnings, market closed / bank holiday, session closed + daily report (user)
        news_view.prepare(news, now)      # user: the news signal is worked out ahead, shown 5 min before
        news_view.resolve_due(now, _news_closes)  # and its result, once the news candle (+ MTG) closed
        tg_notify.tick(now, _trades, _final, ff_calendar.off(_bd_day(now)), news,
                       lambda: signal_hours(now)["nextOpen"])


def _final(t):
    """Result with one martingale step (user: if the trade loses, take the same direction on the
    next minute). MTG entry = close of the trade minute (r1Price), MTG close = r2Price."""
    if t["r1"] in ("win", "draw", "pending", "void"):
        return t["r1"]
    if t["r2"] == "pending":
        return "mtgPending"
    if t["r2"] == "void":
        return "void"                 # no prices to compare the MTG candle: no result (user, 2026-12-23)
    if t["r2"] in ("win", "loss", "draw"):
        return {"win": "mtgWin", "loss": "mtgLoss", "draw": "mtgDraw"}[t["r2"]]
    if t.get("r1Price") is None or t.get("r2Price") is None:
        return "void"
    return {"win": "mtgWin", "loss": "mtgLoss", "draw": "mtgDraw"}[_outcome(t["dir"], t["r1Price"], t["r2Price"])]


def results_summary(now):
    day = lambda t: int((t + BD_OFFSET) // 86400)
    today = day(now)
    with _trades_lock:
        every = [dict(t) for t in _trades if t.get("rule") != EXT_RULE]
    for t in every:
        t["final"] = _final(t)
    trades = [t for t in every if t.get("rule") == RULE_VERSION]

    def tally(items):
        out = {}
        for res in ("r1", "r2"):
            out[res] = {k: sum(1 for t in items if t[res] == k) for k in ("win", "loss", "draw", "pending")}
        return out

    todays = [t for t in trades if day(t["entryTime"]) == today]
    return {
        "today": tally(todays),
        "all": tally(trades),
        "since": trades[0]["signalAt"] if trades else None,
        # last results of every rule (the page shows the last 10 finished ones); 3-star = Yahoo price signals are
        # left out of the result box (user, 2026-12-28) but stay in the counts above and in the file
        "recent": [t for t in every[::-1] if t.get("stars", 0) >= RESULT_MIN_STARS][:40],
        "minStars": RESULT_MIN_STARS,
    }


def locked_signals(now, rule=RULE_VERSION):
    """Signals on screen: locked for the next minute, the trade minute still running, or - after a
    loss (or while the result is not known yet) - the 1-step MTG minute still running."""
    with _trades_lock:
        out = [dict(t) for t in _trades if t.get("rule") == rule and t["signalAt"] <= now
               and now < _card_end(t) + SHOW_RESULT]
    for t in out:
        t["final"] = _final(t)
    return sorted(out, key=lambda t: (-t["entryTime"], t["signalAt"]))


SHOW_RESULT = 10   # seconds the card stays with its WIN / LOSS after the candle closed (user: show it clearly)


def _card_end(t):
    e = t["entryTime"]
    if t["r1"] == "pending":
        return max(e + 60, min(e + 120, clock.now()))   # still waiting for the close price
    if t["r1"] == "loss" and t["r2"] == "pending":
        return min(max(e + 120, clock.now()), e + 180)   # MTG minute running / its close price coming
    return e + (120 if t["r1"] == "loss" else 60)


def tracker_loop():
    while True:
        try:
            early_signals()
            record_and_resolve(analyse(fresh=True))
            _errors.pop("tracker", None)
        except Exception as exc:  # never let the tracker die
            _errors["tracker"] = str(exc)
        # wake at these seconds: 1.6 runs the six models on the candle that has just closed (extension / app;
        # 2.5 / 4 retry if the tracker was busy), 50.1 on the running one (site; 51.5 / 53 retry), the rest
        # check results (right after the close: result at once)
        sec = clock.now() % 60
        marks = (0.8, SIX_FROM + 0.1, 2.5, 4, 8, 12, 15, 25, 35, LOCK_FROM + 0.1, 51.5)
        time.sleep(min((m - sec) % 60 or 60 for m in marks))


API_CACHE_SECONDS = 1.5      # many visitors polling at once share one analysis
_api_cache = {"time": 0, "raw": b"", "gz": b""}
_api_lock = threading.Lock()

STATIC_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml", ".png": "image/png", ".webp": "image/webp", ".ico": "image/x-icon",
}
COMPRESS = {".html", ".js", ".json", ".css", ".svg"}
REVALIDATE = {".html", ".js", ".json"}      # always ask the server (cheap 304) so updates show at once
_static_cache = {}                          # path -> (mtime, size, raw, gz)
_static_lock = threading.Lock()


def build_api():
    """The /api/signals answer. The background tracker locks signals and checks results; a page
    request never waits for Yahoo (old data is refreshed in the background)."""
    data = analyse(fresh=False)
    data["results"] = results_summary(data["serverTime"])
    data["locked"] = locked_signals(data["serverTime"])
    price_of = {r["pair"]: r["price"] for r in data["pairs"]}
    on_screen = sorted({t["pair"] for t in data["locked"]})
    with ThreadPoolExecutor(max_workers=4) as pool:
        got = list(pool.map(lambda p: get_candles(p, price_of.get(p), data["serverTime"]), on_screen))
    data["candles"] = dict(zip(on_screen, got))
    for r in data["pairs"]:   # the small line chart is only drawn for cards on screen
        if r["pair"] not in on_screen:
            r["spark"] = []
        r.pop("hist", None)
    data["lockFrom"] = LOCK_FROM
    data["ml"] = ml_live.info() if ml_live else {"model": False}
    data["six"] = ml_six.info(data["serverTime"]) if ml_six else {"model": False}
    data["hours"] = signal_hours(data["serverTime"])
    data["news"] = ff_calendar.news(data["serverTime"])   # red news: the page warns 20 min before to 20 min after
    for n in data["news"]:                                 # news signal: UP / DOWN per pair from 5 min before (user)
        view = news_view.get(n["t"], data["serverTime"])
        if view:
            n["view"] = view["pairs"]
    data["newsResults"] = news_view.results(data["serverTime"])   # the news signal result box (user)
    data["newsHistory"] = news_view.history(data["serverTime"])   # monthly news signal history (user)
    return json.dumps(_public(data), separators=(",", ":")).encode()


# user (2026-12-22): visitors must not see which indicator the logics use. Only the names sent to
# the page change here; the logics, the saved trades and the results stay exactly the same.
PUBLIC_NAME = {"bb1": "l2", "bb2": "l3", "bb3": "l4"}
PRIVATE_KEYS = {"z", "rsi3", "stretch"}


def _public(x, key=None):
    if isinstance(x, dict):
        return {PUBLIC_NAME.get(k, k): _public(v, k) for k, v in x.items() if k not in PRIVATE_KEYS}
    if isinstance(x, list):
        return [_public(v, key) for v in x]
    if isinstance(x, str):
        if key == "rule":
            return "v" + x.rsplit("-", 1)[-1] if "bb" in x else x   # "mtf+bb-2" -> "v2"
        return PUBLIC_NAME.get(x, x)
    return x


class Handler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"   # keep-alive: no new connection for every file

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(PUBLIC_DIR), **kwargs)

    def _gzip_ok(self):
        return "gzip" in (self.headers.get("Accept-Encoding") or "")

    def _send(self, code, body, ctype, cache, gz_body=None, etag=None, head=False):
        use_gz = gz_body is not None and self._gzip_ok()
        payload = gz_body if use_gz else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("X-Now", f"{clock.now():.3f}")   # exact server clock (the API body can be ~1 s old)
        self.send_header("Cache-Control", cache)
        if gz_body is not None:
            self.send_header("Vary", "Accept-Encoding")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        if etag:
            self.send_header("ETag", etag)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if not head:
            self.wfile.write(payload)

    def _api(self, head=False):
        try:
            with _api_lock:
                if clock.now() - _api_cache["time"] > API_CACHE_SECONDS:
                    raw = build_api()
                    _api_cache.update(time=clock.now(), raw=raw, gz=gzip.compress(raw, 6))
                raw, gz = _api_cache["raw"], _api_cache["gz"]
            self._send(200, raw, "application/json", "no-store", gz, head=head)
        except Exception as exc:
            self._send(500, json.dumps({"error": str(exc)}).encode(), "application/json", "no-store", head=head)

    def _static(self, head=False):
        rel = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if rel.endswith("/"):
            rel += "index.html"
        root = PUBLIC_DIR.resolve()
        f = (root / rel.lstrip("/")).resolve()
        if root not in f.parents or not f.is_file() or f.suffix.lower() not in STATIC_TYPES:
            self.send_error(404)
            return
        ext = f.suffix.lower()
        st = f.stat()
        etag = f'"{int(st.st_mtime)}-{st.st_size}"'
        cache = "no-cache" if ext in REVALIDATE else "public, max-age=604800"
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        with _static_lock:
            hit = _static_cache.get(f)
            if not hit or hit[0] != st.st_mtime or hit[1] != st.st_size:
                raw = f.read_bytes()
                hit = (st.st_mtime, st.st_size, raw, gzip.compress(raw, 9) if ext in COMPRESS else None)
                _static_cache[f] = hit
        self._send(200, hit[2], STATIC_TYPES[ext], cache, hit[3], etag, head)

    def do_GET(self):
        if self.path.startswith("/api/signals"):
            self._api()
        elif self.path.startswith("/api/ext"):
            self._ext()
        elif self.path.startswith("/api/close-signal"):
            self._close_signal()
        elif self.path.startswith("/api/feed/status"):
            self._send(200, json.dumps(crowd_feed.info()).encode(), "application/json", "no-store")
        else:
            self._static()

    def _ext(self):
        """Small answer for the Chrome extension (polled every second by every user): its signals (made at the
        candle close from Quotex prices) with their results. While no pair has Quotex prices: the site's
        Yahoo signals, from the moment their candle starts."""
        now = clock.now()
        keep = ("id", "pair", "dir", "entryTime", "signalAt", "r1", "r2", "final", "feed", "tg", "stars")
        out = []
        lent = [t for t in locked_signals(now) if t.get("ext") and t["entryTime"] <= now]
        for t in locked_signals(now, EXT_RULE) + lent:
            d = {k: t.get(k) for k in keep}
            ck = t.get("checks") or {}
            d["conf"], d["best"] = ck.get("ml"), ck.get("best")
            out.append(d)
        self._send(200, json.dumps({"t": round(now, 3), "locked": out}).encode(), "application/json", "no-store")

    def _close_signal(self):
        """The extension's signals in the form the Android app reads (close_signal.py's answer)."""
        now, m = clock.now(), _ext["minute"]
        cands, closes = [], {}
        if m:
            with _trades_lock:
                mine = [t for t in _trades if t.get("rule") == EXT_RULE and t["entryTime"] == m + 60]
            cands = [{"pair": t["pair"], "name": t["pair"][:3] + "/" + t["pair"][3:], "dir": t["dir"].upper(),
                      "conf": round(100 * t["checks"]["ml"], 1)} for t in mine]
            closes = {p: {str(k): v for k, v in ml_live.closes(p).items() if m - 300 <= k <= m} for p in ml_live.PAIRS}
        out = {"t": round(now, 3), "minute": m, "running": m + 60 if m else None, "cands": cands, "closes": closes,
               "ok": bool(ml_six and ml_six.ready_pairs(now, set(ml_live.PAIRS))) if ml_live else False,
               "hours": [SIGNAL_FROM_H, SIGNAL_TO_H], "error": None}
        self._send(200, json.dumps(out).encode(), "application/json", "no-store")

    def do_POST(self):
        """/api/feed: {"id": browser id, "ticks": [[pair, time, price], ...]} from the extension."""
        if not self.path.startswith("/api/feed") or not crowd_feed.enabled():
            self.send_error(404)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= 200_000:
                raise ValueError("size")
            body = json.loads(self.rfile.read(n))
            # nginx appends the real address last; a browser can only fake the ones before it
            ip = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip() or self.client_address[0]
            out = crowd_feed.post(body.get("id"), ip, body.get("ticks"), body.get("candles"))
            self._send(200, json.dumps(out).encode(), "application/json", "no-store")
        except Exception:
            self._send(400, b'{"error":"bad request"}', "application/json", "no-store")

    def do_HEAD(self):
        if self.path.startswith("/api/signals"):
            self._api(head=True)
        else:
            self._static(head=True)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    _load_trades()
    clock.start()          # first: every candle boundary uses the corrected time
    fast_feed.start(PAIRS)
    otc_feed.watch_real(PAIRS)
    if ml_live and ml_live.available():
        print(f"Quotex candles from disk: {ml_live.load_saved()} pairs", flush=True)
        ml_live.start_saver()              # data/qx_bars.json every 10 min: a restart only fetches the gap
        otc_feed.watch_ml(ml_live.PAIRS)   # Quotex ticks of the 20 live pairs -> the six-model signal
        crowd_feed.start(ml_live.PAIRS, ml_live.add_tick, fast_feed.live,   # ... and from the users' browsers
                         yahoo_bars.closes if yahoo_bars else None,
                         lambda: otc_feed.status().get("state") == "on")
        if yahoo_bars:
            yahoo_bars.start(ml_live.PAIRS)   # fallback candles for pairs without Quotex prices
            fast_feed.on_yahoo = yahoo_bars.add_live   # ... and their running candle (signal at second 50)
    otc_feed.start()
    ff_calendar.start()
    print("Quotex OTC: " + ("on" if otc_feed.enabled() else "off - set QUOTEX_EMAIL and QUOTEX_PASSWORD to switch it on"), flush=True)
    if getattr(otc_feed, "PROXY", ""):   # show only where the proxy is, never its login
        print("Quotex proxy: on (" + otc_feed.PROXY.rsplit("@", 1)[-1] + ")", flush=True)
    six_ok = bool(ml_six and ml_live and ml_live.available() and ml_six.available())
    if six_ok and (otc_feed.enabled() or crowd_feed.enabled()):
        print(f"Six-model signal: on (a pair starts once it has {ml_six.MIN_DAYS:g} days of Quotex candles)", flush=True)
    elif six_ok:
        print("Six-model signal: OFF - needs the Quotex login (QUOTEX_EMAIL / QUOTEX_PASSWORD) for Quotex's prices", flush=True)
    else:
        why = (ml_six.status["error"] if ml_six else None) or "needs numpy, pandas, joblib, scikit-learn 1.9.1 and models/"
        print(f"Six-model signal: OFF - {why}", flush=True)
    threading.Thread(target=tracker_loop, daemon=True).start()
    print(f"Signal server running:  http://{'localhost' if HOST == '127.0.0.1' else HOST}:{PORT}", flush=True)
    print(f"Signal results are saved in {RESULTS_FILE}")
    print("Press Ctrl+C to stop.")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
