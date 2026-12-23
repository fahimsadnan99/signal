"""Inputs of the real-market ML signal (user, 2026-12-23: the ML logic replaces the old rules).

One function turns 1-minute candles of the 20 Quotex live pairs into the model's inputs. Training
(F:\\AI\\temp\\indicator\\models\\train_qx20.py) and the live server call the SAME code, so what the
model sees live is exactly what it learned from. Needs only numpy.

bars: {pair: {minute_start_unix: (open, high, low, close)}}
Returns (T, feats, have): T the minute grid, feats[pair] a float32 array (len(T), len(FEATS)) where
row i describes the candle that STARTED at T[i] (the model predicts the candle after it), and
have[pair] True where the pair had its own candle that minute.
"""
import numpy as np

PAIRS = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "EURGBP", "EURJPY", "GBPJPY", "AUDJPY",
         "EURAUD", "EURCAD", "EURCHF", "GBPAUD", "GBPCAD", "GBPCHF", "AUDCAD", "AUDCHF", "CADJPY", "CHFJPY"]
CUR = ("EUR", "GBP", "USD", "JPY", "AUD", "CAD", "CHF")
FEATS = ["volr", "res3", "catch", "basis", "dbasis", "basis5", "catch2", "ea", "eb",
         "catch3", "catch5", "own1", "own2", "own3", "str5", "str15", "strl1", "vol60", "basis15",
         "pair", "body0", "up0", "lo0", "rng0", "body1", "up1", "lo1", "rng1", "pos20", "hour_sin", "hour_cos"]
HISTORY = 700        # minutes of candles the live server keeps (the slowest input looks 600 minutes back)


def _rs(x, n):
    """Rolling standard deviation over the last n values (fewer at the start)."""
    s = np.convolve(x, np.ones(n), "full")[:len(x)]
    q = np.convolve(x * x, np.ones(n), "full")[:len(x)]
    return np.sqrt(np.clip(q / n - (s / n) ** 2, 1e-18, None))


def _sum(x, n):
    return np.convolve(x, np.ones(n), "full")[:len(x)]


def _lag(a, k):
    return np.r_[np.zeros(k), a[:-k]]


def _third(p):
    """Third currency of the pair's triangle; both legs are among the 20 pairs."""
    x = "EUR" if "USD" in p else "USD"
    return "JPY" if x in p else x          # EURUSD: through EURJPY and USDJPY


def build(bars, pairs=PAIRS):
    pairs = [p for p in pairs if bars.get(p)]
    T = np.array(sorted(set().union(*[set(bars[p]) for p in pairs])), dtype=np.int64)
    n = len(T)
    step_ok = np.r_[False, np.diff(T) == 60]          # no move across a gap (weekend, missing data)
    O, H, L, C, LC, R, HAVE = {}, {}, {}, {}, {}, {}, {}
    for p in pairs:
        m = bars[p]
        idx = np.searchsorted(T, np.array(list(m), dtype=np.int64))
        v = np.array(list(m.values()), dtype=float)
        c = np.full(n, np.nan)
        c[idx] = v[:, 3]
        have = ~np.isnan(c)
        first = int(np.argmax(have))
        c[:first] = c[first]
        last = np.maximum.accumulate(np.where(~np.isnan(c), np.arange(n), 0))
        c = c[last]                                    # a missing minute = a flat candle at the last close
        o, h, l = c.copy(), c.copy(), c.copy()
        o[idx], h[idx], l[idx] = v[:, 0], v[:, 1], v[:, 2]
        O[p], H[p], L[p], C[p], HAVE[p] = o, h, l, c, have
        LC[p] = np.log(c)
        R[p] = np.where(step_ok, np.diff(LC[p], prepend=LC[p][0]), 0.0)

    # currency strength: each currency's mean move against the others, this minute
    ssum = {c: np.zeros(n) for c in CUR}
    scnt = {c: np.zeros(n) for c in CUR}
    for p in pairs:
        a, b = p[:3], p[3:]
        ssum[a] += R[p]; scnt[a] += 1
        ssum[b] -= R[p]; scnt[b] += 1
    STR = {c: ssum[c] / np.maximum(scnt[c], 1) for c in CUR}

    def leg(a, x):
        if a + x in LC:
            return LC[a + x]
        if x + a in LC:
            return -LC[x + a]
        return None

    hour = (T % 86400) / 3600.0
    hs, hc = np.sin(hour / 24 * 2 * np.pi), np.cos(hour / 24 * 2 * np.pi)
    out = {}
    for pi, p in enumerate(PAIRS):
        if p not in LC:
            continue
        a, b = p[:3], p[3:]
        r = R[p]
        sd20 = _rs(r, 20)
        F = {}
        # the move the rest of the market says this pair should have made, minus what it made
        exp = (ssum[a] - r) / np.maximum(scnt[a] - 1, 1) - (ssum[b] + r) / np.maximum(scnt[b] - 1, 1)
        F["res3"] = (_sum(r, 3) - _sum(exp, 3)) / (sd20 * np.sqrt(3))
        F["catch"] = (exp - r) / sd20
        F["volr"] = sd20 / _rs(r, 240)
        F["own1"], F["own2"], F["own3"] = r / sd20, _lag(r, 1) / sd20, _lag(r, 2) / sd20
        F["vol60"] = _rs(r, 60) / np.maximum(_rs(r, 600), 1e-12)
        sdiff = STR[a] - STR[b]
        F["str5"] = _sum(sdiff - r, 5) / sd20
        F["str15"] = _sum(sdiff - r, 15) / sd20
        F["strl1"] = _lag(sdiff, 1) / sd20
        x = _third(p)
        la, lb = leg(a, x), leg(b, x)
        if la is not None and lb is not None:
            bas = LC[p] - (la - lb)                    # how far the pair is from its two legs
            db = np.where(step_ok, np.diff(bas, prepend=bas[0]), 0.0)
            sd = _rs(db, 60)
            F["basis"] = (bas - _sum(bas, 60) / 60) / sd
            F["basis15"] = (bas - _sum(bas, 15) / 15) / sd
            F["dbasis"] = db / sd
            F["basis5"] = (bas - np.r_[bas[:5], bas[:-5]]) / sd
            ra = np.where(step_ok, np.diff(la, prepend=la[0]), 0.0)
            rb = np.where(step_ok, np.diff(lb, prepend=lb[0]), 0.0)
            g = (ra - rb) - r
            for k in (2, 3, 5):
                F[f"catch{k}"] = _sum(g, k) / sd20
            F["ea"], F["eb"] = ra / sd20, rb / sd20
        o, h, l, c = O[p], H[p], L[p], C[p]
        sdp = sd20 * c
        body, up, lo, rng = (c - o) / sdp, (h - np.maximum(o, c)) / sdp, (np.minimum(o, c) - l) / sdp, (h - l) / sdp
        for k, arr in (("body", body), ("up", up), ("lo", lo), ("rng", rng)):
            F[k + "0"], F[k + "1"] = arr, _lag(arr, 1)
        hp, lp = np.r_[np.full(19, h[0]), h], np.r_[np.full(19, l[0]), l]
        hi20 = np.lib.stride_tricks.sliding_window_view(hp, 20).max(axis=1)
        lo20 = np.lib.stride_tricks.sliding_window_view(lp, 20).min(axis=1)
        F["pos20"] = (c - lo20) / np.maximum(hi20 - lo20, 1e-12)
        F["pair"] = np.full(n, float(pi))
        F["hour_sin"], F["hour_cos"] = hs, hc
        X = np.column_stack([F.get(k, np.zeros(n)) for k in FEATS])
        out[p] = np.nan_to_num(X, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32)
    return T, out, HAVE
