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
            if len(b) > MF.HISTORY + 120:
                for k in sorted(b)[:len(b) - MF.HISTORY - 60]:
                    del b[k]
        else:
            r[1], r[2], r[3] = max(r[1], price), min(r[2], price), price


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
