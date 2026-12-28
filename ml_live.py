"""Real-market ML signal engine (user, 2026-12-23: the ML logic replaces the old rules; old rules kept in
git tag backup1).

Flow (user, 2026-12-24): at second 50-55 the model reads Quotex's running candle and the strongest pair is
locked with its time and UP / DOWN; the UP / DOWN sticker follows the moment the candle starts. No AVOID.
Tested on November ticks (10 days, 14:00-24:00 BD, direction fixed at second 50, entry at the close, 1 a minute):
  58%+ sure: 142/day, first trade 53.2%, with 1 MTG 75.1%
  60%+ sure:  56/day, first trade 55.3%, with 1 MTG 76.6%   <- default
  62%+ sure:  21/day, first trade 54.8%, with 1 MTG 77.4%
The same model on the FINISHED candle (no time to send it) would win 62-64%; at second 50 it cannot know
the last 10 seconds.

Prices: Quotex's own live ticks (otc_feed streams the 20 live pairs into add_tick) turned into 1-minute
candles here, after ~12 hours of Quotex 1-minute history at start (add_history). Inputs: ml_features.py,
model: ml_model.py (models/qx20.npz).
"""
import json
import os
import threading
import time

import numpy as np

import ml_features as MF
from ml_model import DEFAULT, Model

PAIRS = MF.PAIRS
LOCK_CONF = float(os.environ.get("ML_LOCK_CONF", "0.10"))     # |p - 0.5| at second 50-55 to lock a signal (60%)
TICK_MAX_AGE = 20     # a pair with no tick for this long is not used (market closed / feed stuck)
WARM = 620            # minutes of history a pair needs before it can be used (slowest input: 600)
# The six-model signal (ml_six.py) reads days of these candles (its 4-hour trend needs them), so keep more
# than the ML1 inputs need and save them to disk: a restart then only fetches the gap from Quotex.
KEEP_DAYS = float(os.environ.get("SIX_HISTORY_DAYS", "10"))
KEEP_MIN = max(MF.HISTORY + 120, int(KEEP_DAYS * 1440) + 120)
SAVE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "qx_bars.json")
SAVE_EVERY = 600      # seconds

_lock = threading.Lock()
_bars = {p: {} for p in PAIRS}      # minute start -> [open, high, low, close], Quotex's price
_last = {p: 0.0 for p in PAIRS}     # time of the newest tick (Quotex's clock)
_seen = {p: 0.0 for p in PAIRS}     # our clock when that tick arrived
_model = None
status = {"model": DEFAULT.exists(), "history": {}, "ticks": 0, "error": None}


def model():
    global _model
    if _model is None and DEFAULT.exists():
        _model = Model()
    return _model


def available():
    return model() is not None


def add_history(pair, rows, now):
    """Quotex 1-minute candles {minute: [o, h, l, c]} loaded at start; ticks keep them up to date."""
    running = int(now) // 60 * 60
    with _lock:
        b = _bars.setdefault(pair, {})
        for m, v in rows.items():
            if m < running or m not in b:
                b[m] = list(v)
        status["history"][pair] = len(b)


def add_tick(pair, t, price):
    with _lock:
        if t < _last.get(pair, 0) or price <= 0:    # equal times are normal: several ticks in one ms
            return
        _last[pair], _seen[pair] = t, time.time()
        status["ticks"] += 1
        m = int(t) // 60 * 60
        b = _bars.setdefault(pair, {})
        r = b.get(m)
        if r is None:
            b[m] = [price, price, price, price]
            if len(b) > KEEP_MIN + 60:
                for k in sorted(b)[:len(b) - KEEP_MIN]:
                    del b[k]
        else:
            r[1], r[2], r[3] = max(r[1], price), min(r[2], price), price


def history_seconds(pair, now):
    """How far back Quotex history should be fetched for this pair: the whole KEEP_DAYS, or only the gap
    since the newest saved candle (plus an hour of overlap) when the disk copy already holds the rest."""
    with _lock:
        b = _bars.get(pair) or {}
        if b and min(b) <= now - KEEP_DAYS * 86400 + 3600:
            return int(max(now - max(b) + 3600, (MF.HISTORY + 20) * 60))
    return int(KEEP_DAYS * 86400)


def snapshot(lo, hi):
    """{pair: {minute: (o, h, l, c)}} of the candles that start between lo and hi (both included)."""
    with _lock:
        return {p: {m: tuple(v) for m, v in b.items() if lo <= m <= hi} for p, b in _bars.items() if b}


def count(pair, lo, hi):
    """How many finished 1-minute candles of [lo, hi) are there."""
    with _lock:
        b = _bars.get(pair) or {}
        return sum(1 for m in range(lo, hi, 60) if m in b)


def last_gap(pair, lo, hi, ok):
    """The newest minute of [lo, hi) without a candle (only minutes where ok(minute)), or None."""
    with _lock:
        b = _bars.get(pair) or {}
        return next((m for m in range(hi - 60, lo - 60, -60) if m not in b and ok(m)), None)


history_ok = None     # set by crowd_feed: (pair, now) -> are the candles complete enough for a signal?


def days_of_history(pair, now):
    with _lock:
        b = _bars.get(pair)
        return (now - min(b)) / 86400 if b else 0.0


def tick_fresh(pair):
    return time.time() - _seen.get(pair, 0) <= TICK_MAX_AGE


def save():
    """Write the finished candles to data/qx_bars.json (atomic replace)."""
    now = time.time()
    with _lock:
        data = {p: [[m, *v] for m, v in sorted(b.items()) if m + 60 <= now] for p, b in _bars.items() if b}
    if not data:
        return
    os.makedirs(os.path.dirname(SAVE_FILE), exist_ok=True)
    tmp = SAVE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(tmp, SAVE_FILE)


def load_saved(now=None):
    """Read data/qx_bars.json at start (candles older than KEEP_DAYS are dropped)."""
    now = now or time.time()
    try:
        with open(SAVE_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return 0
    lo = now - KEEP_DAYS * 86400 - 3600
    n = 0
    for p, rows in data.items():
        if p in _bars:
            add_history(p, {int(r[0]): r[1:5] for r in rows if r[0] >= lo}, now)
            n += 1
    return n


def _saver():
    while True:
        time.sleep(SAVE_EVERY)
        try:
            save()
        except Exception as exc:          # a full disk must not stop the signals
            status["error"] = f"save: {exc}"


def start_saver():
    threading.Thread(target=_saver, name="qx-bars-save", daemon=True).start()


def _warm(pair, now):
    """History reaches back far enough (a quiet pair can miss minutes, so not counted by candles)."""
    b = _bars.get(pair)
    return bool(b) and min(b) <= now - WARM * 60


def ready_pairs(now):
    """Pairs with fresh ticks and enough history."""
    with _lock:
        return [p for p in PAIRS if time.time() - _seen[p] <= TICK_MAX_AGE and _warm(p, now)]


def predict(minute, pairs):
    """{pair: p_up} for the candle that started at `minute`, as far as it has run."""
    if not available() or not pairs:
        return {}
    lo = minute - MF.HISTORY * 60
    with _lock:
        bars = {p: {m: tuple(v) for m, v in b.items() if lo <= m <= minute} for p, b in _bars.items() if b}
    try:
        T, F, have = MF.build(bars)
    except Exception as exc:                     # never let a bad candle stop the server
        status["error"] = f"inputs: {exc}"
        return {}
    if not len(T) or T[-1] != minute:
        return {}
    use = [p for p in pairs if p in F and have[p][-1]]
    if not use:
        return {}
    pr = model().p_up(np.vstack([F[p][-1] for p in use]))
    status["error"] = None
    return dict(zip(use, (float(x) for x in pr)))


def pick(minute, allowed, k):
    """Second 50-55: the k pairs the model is surest about: [(pair, p_up)]."""
    pairs = [p for p in ready_pairs(minute) if p in allowed]
    pr = predict(minute, pairs)
    ranked = sorted(((abs(p - .5), pair, p) for pair, p in pr.items() if abs(p - .5) >= LOCK_CONF), reverse=True)
    return [(pair, p) for _, pair, p in ranked[:k]]


def price(pair):
    """Latest Quotex price of the pair (None before the first tick)."""
    with _lock:
        b = _bars.get(pair)
        return b[max(b)][3] if b else None


def closes(pair):
    """{minute: close} of this pair's finished Quotex candles (for the results)."""
    with _lock:
        last = _last.get(pair, 0)
        return {m: v[3] for m, v in _bars.get(pair, {}).items() if m + 60 <= last}


def info():
    with _lock:
        fresh = sum(1 for p in PAIRS if time.time() - _seen[p] <= TICK_MAX_AGE)
        warm = sum(1 for p in PAIRS if _warm(p, time.time()))
    return {"model": available(), "fresh": fresh, "warm": warm, "ticks": status["ticks"], "error": status["error"],
            "lockConf": 50 + 100 * LOCK_CONF}
