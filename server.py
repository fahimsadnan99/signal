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
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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


def get_source(key):
    """Return {pair: (timestamps, closes)} for one download, using the cache."""
    cfg = SOURCES[key]
    with _cache_lock:
        hit = _cache.get(key)
    if hit and time.time() - hit["time"] < cfg["ttl"]:
        return hit["data"]

    with _fetch_locks[key]:
        with _cache_lock:
            hit = _cache.get(key)
        if hit and time.time() - hit["time"] < cfg["ttl"]:
            return hit["data"]
        try:
            data = {}
            for i in range(0, len(PAIRS), BATCH):
                data.update(_fetch_batch(PAIRS[i:i + BATCH], cfg["interval"], cfg["range"]))
            with _cache_lock:
                _cache[key] = {"time": time.time(), "data": data}
            _errors.pop(key, None)
            return data
        except Exception as exc:  # keep serving old data if a fetch fails, retry in RETRY_SECONDS
            _errors[key] = str(exc)
            retry_at = time.time() - cfg["ttl"] + RETRY_SECONDS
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


def build_pair_series(src, pair):
    series = {k: src[k].get(pair, ([], [])) for k in src}
    series["4h"] = to_4h(*series["1h"])
    return series


def get_backtest():
    with _backtest_lock:
        if _backtest["data"] and time.time() - _backtest["time"] < BACKTEST_TTL:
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
            _backtest.update(time=time.time(), data=data)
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
    cands = sorted((r for r in rows if r["strong"] and r["signal"] in ("up", "down") ),
                   key=lambda r: (r["checks"].get("winPct") or 0, r["stars"], r["score"]), reverse=True)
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

def analyse():
    with ThreadPoolExecutor(max_workers=len(LIVE_SOURCES)) as pool:
        results = dict(zip(LIVE_SOURCES, pool.map(get_source, LIVE_SOURCES)))
    bt = get_backtest() if BACKTEST_ENABLED else {"perPair": {}, "byConfluence": {}, "byKind": {}, "days": 0}

    now = time.time()
    rows = []
    for pair in PAIRS:
        series = build_pair_series(results, pair)
        tfs = {tf: trend_of(series[tf][1]) for tf in TIMEFRAMES}
        sig = signal_for(tfs)

        price_ts, price_c = series["1m"] if series["1m"][1] else series["5m"]
        day_c = series["1d"][1]
        price = price_c[-1] if price_c else None
        prev_day = day_c[-2] if len(day_c) >= 2 else None
        stale = (now - price_ts[-1] > 600) if price_ts else True

        sr = SupportResistance(series)
        levels, atr = sr.levels_at(now)
        recent = price_c[-RECENT_BARS:]
        d = decide(sig, tfs[CONFIRM_TF]["move"], price, levels, atr, sum(recent) / len(recent)) if price else dict(
            sig, kind="trend", level=None, nearLevel=False)

        pair_hist = bt["perPair"].get(pair) or {}
        active = d["signal"] in ("up", "down")
        stars, points = confluence_score(d, tfs, price, max(recent), min(recent), atr) if active else (0, [])
        match = matching_timeframes(d["signal"], tfs) if active else 0
        strong, checks = strong_setup(d, price_c, atr) if active else (False, {})
        mscore = 0
        if SIGNAL_MODE == "mtf":
            m = mtf_signal(price_c, atr, tfs, sig) if price else None
            d = dict(d, signal=m["signal"] if m else "wait", kind="mtf")
            stars, points, checks = (m["stars"], [], m["checks"]) if m else (0, [], {})
            strong, match, mscore = bool(m), 0, (m["score"] if m else 0)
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
            "price": price,
            "changePct": ((price - prev_day) / prev_day * 100) if price and prev_day else None,
            "updated": price_ts[-1] if price_ts else None,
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
        "pairs": rows,
    }


# --------------------------------------------------------------- results ----
# Live record of every signal the page shows (4★/5★): it is saved when it first
# appears, entered at the open of the NEXT 1m candle, and checked when that
# candle (1-minute expiry) and the one after it (2-minute expiry) have closed.
# Entry price = close of the candle the signal appeared in (= next candle's open).
# Prices come from Yahoo, so a broker's own feed can differ by a few points.

RESULT_MIN_STARS = 4
LOCK_FROM, LOCK_TO = 50, 58   # seconds of the minute when the next minute's signals are locked
LOCK_MAX = 2                  # user: 1 or 2 strong signals per minute
RULE_VERSION = "mtf-1"   # results are shown for the current rule only (older ones stay in the file)
RESULTS_FILE = Path(__file__).parent / "data" / "results.json"
RESULTS_KEEP = 2000
TRACK_EVERY = 20             # seconds between background checks (also runs with no browser open)
VOID_AFTER = 20 * 60         # no price data this long after entry (market closed) -> void
BD_OFFSET = 6 * 3600         # Bangladesh time, for "today"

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


def record_and_resolve(data):
    now = data["serverTime"]
    src = get_source("1m")
    changed = False
    with _trades_lock:
        # Lock the next minute's signals 10-2 seconds before the candle closes. A locked signal stays on
        # screen for the whole trade minute, then leaves and its result shows (user, 2026-12-21).
        sec = now % 60
        if LOCK_FROM <= sec < LOCK_TO:
            entry = int(now) // 60 * 60 + 60
            have = [t for t in _trades if t.get("rule") == RULE_VERSION and t["entryTime"] == entry]
            taken = {t["pair"] for t in have}
            picks = sorted((r for r in data["pairs"] if r["strong"] and r["signal"] in ("up", "down")
                            and r["stars"] >= RESULT_MIN_STARS and r["pair"] not in taken),
                           key=lambda r: r.get("rank") or 99)
            for r in picks[:max(0, LOCK_MAX - len(have))]:
                _trades.append({
                    "id": f"{r['pair']}-{entry}", "rule": RULE_VERSION,
                    "pair": r["pair"], "dir": r["signal"], "kind": r["kind"], "stars": r["stars"],
                    "checks": r.get("checks") or {}, "signalAt": now, "signalPrice": r["price"],
                    "entryTime": entry, "entryPrice": None,
                    "r1": "pending", "r1Price": None, "r2": "pending", "r2Price": None,
                })
                changed = True

        for t in _trades:
            if t["r2"] != "pending":
                continue
            ts, cl = src.get(t["pair"], ([], []))
            minutes = {}
            for stamp, c in zip(ts, cl):
                minutes[int(stamp) // 60 * 60] = c
            last = max(minutes) if minutes else 0
            e = t["entryTime"]
            if t["entryPrice"] is None and last >= e:
                t["entryPrice"] = _close_at(minutes, e - 60)
                changed = True
            if t["entryPrice"] is not None:
                for res, bar in (("r1", e), ("r2", e + 60)):
                    if t[res] == "pending" and last >= bar + 60:
                        close = _close_at(minutes, bar)
                        t[res], t[res + "Price"] = _outcome(t["dir"], t["entryPrice"], close), close
                        changed = True
            if t["r2"] == "pending" and now - e > VOID_AFTER:
                for res in ("r1", "r2"):
                    if t[res] == "pending":
                        t[res] = "void"
                changed = True
        if changed:
            del _trades[:-RESULTS_KEEP]
            _save_trades()


def _final(t):
    """Result with one martingale step (user: if the trade loses, take the same direction on the
    next minute). MTG entry = close of the trade minute (r1Price), MTG close = r2Price."""
    if t["r1"] in ("win", "draw", "pending", "void"):
        return t["r1"]
    if t["r2"] == "pending":
        return "mtgPending"
    if t["r2"] == "void" or t.get("r1Price") is None or t.get("r2Price") is None:
        return "mtgLoss"
    return {"win": "mtgWin", "loss": "mtgLoss", "draw": "mtgDraw"}[_outcome(t["dir"], t["r1Price"], t["r2Price"])]


def results_summary(now):
    day = lambda t: int((t + BD_OFFSET) // 86400)
    today = day(now)
    with _trades_lock:
        every = [dict(t) for t in _trades]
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
        "recent": every[::-1][:150],   # last results of every rule: the user wants to see what the shown signals did
        "minStars": RESULT_MIN_STARS,
    }


def locked_signals(now):
    """Signals on screen: locked for the next minute, the trade minute still running, or - after a
    loss (or while the result is not known yet) - the 1-step MTG minute still running."""
    with _trades_lock:
        out = [dict(t) for t in _trades if t.get("rule") == RULE_VERSION and t["signalAt"] <= now and (
            t["entryTime"] + 60 > now or (t["entryTime"] + 120 > now and t["r1"] in ("pending", "loss")))]
    return sorted(out, key=lambda t: (-t["entryTime"], t["signalAt"]))


def tracker_loop():
    while True:
        try:
            record_and_resolve(analyse())
            _errors.pop("tracker", None)
        except Exception as exc:  # never let the tracker die
            _errors["tracker"] = str(exc)
        # wake at these seconds: 50/54 lock the next minute's signals, the rest check results
        sec = time.time() % 60
        marks = (2, 6, 10, 15, 25, 35, LOCK_FROM + 0.5, LOCK_FROM + 4.5)   # early seconds: catch the 1m result fast
        time.sleep(min((m - sec) % 60 or 60 for m in marks))


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(PUBLIC_DIR), **kwargs)

    def do_GET(self):
        if self.path.startswith("/api/signals"):
            try:
                data = analyse()
                record_and_resolve(data)
                data["results"] = results_summary(data["serverTime"])
                data["locked"] = locked_signals(data["serverTime"])
                data["lockFrom"] = LOCK_FROM
                body = json.dumps(data).encode()
                self.send_response(200)
            except Exception as exc:
                body = json.dumps({"error": str(exc)}).encode()
                self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    _load_trades()
    threading.Thread(target=tracker_loop, daemon=True).start()
    print(f"Signal server running:  http://{'localhost' if HOST == '127.0.0.1' else HOST}:{PORT}", flush=True)
    print(f"Signal results are saved in {RESULTS_FILE}")
    print("Press Ctrl+C to stop.")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
