"""Inputs for the six signal models (ML4 ML8 ML5 ML7 ML11 ML6), computed from 1-minute candles.
Copied from TraderSadnan-Models/features.py (F: drive, 2026-12-24); keep the two the same.

Same formulas as the research scripts (otc_mc.pair_table, mc50.candle_cols, combo_ml.pa_table, combo2 atoms,
d:\\indicator\\ml_features.build), so a live row equals the row the models were trained on.

bars: {pair: {minute_start_unix: (open, high, low, close)}} for the 20 pairs in ml_features.PAIRS - the same
structure close_signal.py keeps. Give at least 10 days of history per pair: the 4-hour EMA50 and the 30-minute
EMA50 need it to match the training values.
"""
import numpy as np
import pandas as pd

import ml_features as MF
from ml_model import Model

_ML1 = None


def _arrays(pair_bars):
    df = pd.DataFrame([(t, *v) for t, v in pair_bars.items()], columns=["t", "o", "h", "l", "c"]).dropna()
    df = df.drop_duplicates("t").set_index("t").sort_index()
    grid = np.arange(df.index.min(), df.index.max() + 60, 60)
    df = df.reindex(grid)
    df["c"] = df["c"].ffill()
    for k in "ohl":
        df[k] = df[k].fillna(df["c"])
    return grid, *(df[k].to_numpy(float) for k in "ohlc")


def candle_cols(o, h, l, c, sd):
    body = np.abs(c - o)
    rng = np.maximum(h - l, 1e-12)
    uw = h - np.maximum(o, c)
    lw = np.minimum(o, c) - l
    col = np.sign(c - o)
    strong = (np.abs(uw - lw) <= 0.3 * rng) | ((uw + lw) <= 0.1 * rng)
    press = ((col > 0) & (lw >= body)) | ((col < 0) & (uw >= body))
    weak = ((col > 0) & ((uw >= 1.5 * body) | (uw > 2 * lw))) | ((col < 0) & ((lw >= 1.5 * body) | (lw > 2 * uw)))
    score = np.where(strong | press, 10.0, np.where(weak, 3.0, 6.0))
    sym = 1 - np.abs(uw - lw) / rng
    trap1 = (col > 0) & (uw > 0) & (body > 0.3 * uw)
    trap1s = (col < 0) & (lw > 0) & (body > 0.3 * lw)
    return dict(col=col, body=body / sd, uw=uw / rng, lw=lw / rng, rng=rng / sd, score=score, sym=sym,
                strong=strong * 1.0, press=press * 1.0, weak=weak * 1.0, trap=trap1 * 1.0 - trap1s * 1.0)


def mc_feats(grid, o, h, l, c):
    """Master Class + Bollinger inputs for every minute of the grid (otc_mc.pair_table)."""
    lr = np.diff(np.log(c), prepend=np.log(c[0]))
    sdp = np.maximum(pd.Series(lr).rolling(60, min_periods=20).std().to_numpy() * c, 1e-9)
    F, names = [], []

    def add(n, v):
        names.append(n)
        F.append(np.asarray(v, float))

    cc = candle_cols(o, h, l, c, sdp)
    lag = lambda a, k: np.r_[np.full(k, np.nan), a[:-k]] if k else a   # noqa: E731
    for k in range(0, 6):
        for key in ("col", "body", "uw", "lw", "score", "sym", "trap"):
            add(f"c{k}_{key}", lag(cc[key], k))
    sc, col, body = cc["score"], cc["col"], cc["body"]
    for n in (3, 5):
        add(f"strength{n}", pd.Series(sc).rolling(n).mean().to_numpy())
        add(f"buyer{n}", pd.Series(np.where(col > 0, sc, np.nan)).rolling(n, min_periods=1).mean().to_numpy())
        add(f"seller{n}", pd.Series(np.where(col < 0, sc, np.nan)).rolling(n, min_periods=1).mean().to_numpy())
    run_len, grow = np.zeros(len(c)), np.zeros(len(c))
    for j in range(1, len(c)):
        if col[j] != 0 and col[j] == col[j - 1]:
            run_len[j] = run_len[j - 1] + 1
            grow[j] = grow[j - 1] + (1 if body[j] > body[j - 1] else -1)
    add("run", run_len * col)
    add("flow", grow)
    add("minizone6", pd.Series((np.r_[0, np.diff(col)] != 0) * 1.0).rolling(6).sum().to_numpy())
    s = pd.Series(c, index=grid)
    for tf, sec in (("15m", 900), ("30m", 1800)):
        g = s.groupby(s.index // sec * sec).last()
        e20, e50 = g.ewm(span=20, adjust=False).mean().to_numpy(), g.ewm(span=50, adjust=False).mean().to_numpy()
        k = np.maximum(np.searchsorted(g.index.to_numpy(), grid // sec * sec) - 1, 0)
        f, sl = e20[k] * 20 / 21 + c / 21, e50[k] * 50 / 51 + c / 51
        add(f"trend{tf}", np.sign(f - sl))
        add(f"dist{tf}", (c - f) / sdp)
    add("room_up", (pd.Series(h).rolling(240).max().to_numpy() - c) / sdp)
    add("room_dn", (c - pd.Series(l).rolling(240).min().to_numpy()) / sdp)
    add("upwicks20", pd.Series((cc["uw"] >= 0.5) * 1.0).rolling(20).sum().to_numpy())
    add("lowicks20", pd.Series((cc["lw"] >= 0.5) * 1.0).rolling(20).sum().to_numpy())
    add("to_hi20", (pd.Series(h).rolling(20).max().to_numpy() - c) / sdp)
    add("to_lo20", (c - pd.Series(l).rolling(20).min().to_numpy()) / sdp)
    leg_now = (pd.Series(c) - pd.Series(c).shift(30)).to_numpy()
    leg_prev = (pd.Series(c).shift(30) - pd.Series(c).shift(60)).to_numpy()
    add("leg_now", leg_now / sdp)
    add("leg_ratio", np.clip(leg_now / np.where(np.abs(leg_prev) > 1e-12, leg_prev, np.nan), -5, 5))
    w = pd.Series(c).rolling(20)
    z = ((pd.Series(c) - w.mean()) / w.std(ddof=0)).to_numpy()
    d = np.diff(c, prepend=c[0])
    au = pd.Series(np.maximum(d, 0)).ewm(alpha=1 / 3, adjust=False).mean().to_numpy()
    ad = pd.Series(np.maximum(-d, 0)).ewm(alpha=1 / 3, adjust=False).mean().to_numpy()
    rsi = 100 - 100 / (1 + au / np.maximum(ad, 1e-12))
    ema20 = pd.Series(c).ewm(span=20, adjust=False).mean().to_numpy()
    add("bb_z", z)
    add("rsi3", rsi)
    add("stretch", (c - ema20) / sdp)
    return pd.DataFrame(np.column_stack(F), columns=names)


def pa_feats(grid, o, h, l, c, I, pair):
    """Price Action levels at the close of the candles at positions I (combo_ml.pa_table)."""
    pip = 0.01 if pair.endswith("JPY") else 0.0001
    I = np.asarray(I)
    dc = np.diff(c, prepend=c[0])
    sd = pd.Series(dc).rolling(60, min_periods=20).std().to_numpy()
    sd = np.where(np.isfinite(sd) & (sd > 0), sd, pip)
    tol = 0.3 * sd[I]
    p = c[I]
    came = np.sign(c[I] - c[I - 1])
    body = np.abs(c - o); rng = h - l
    g = np.sign(c - o)
    J = I[:, None] + np.arange(-180, -5)[None, :]
    F = {}

    def touch(lv, mask=None):
        t = np.abs(lv - p[:, None]) <= tol[:, None]
        return t if mask is None else t & mask

    avgb = np.maximum(body[J].mean(1), 1e-12)
    big = body[J] >= 2 * avgb[:, None]
    th = touch(((o + c) / 2)[J], big)
    F["half_sup"] = (th & (g[J] > 0)).sum(1); F["half_res"] = (th & (g[J] < 0)).sum(1)
    gp = np.r_[0, g[:-1]]; bp = np.r_[0, body[:-1]]
    op = np.r_[o[0], o[:-1]]; cp = np.r_[c[0], c[:-1]]; lp = np.r_[l[0], l[:-1]]; hp = np.r_[h[0], h[:-1]]
    engB = (g == 1) & (gp == -1) & (c >= op) & (o <= cp) & (bp >= 0.5 * body)
    engS = (g == -1) & (gp == 1) & (c <= op) & (o >= cp) & (bp >= 0.5 * body)
    F["eng_sup"] = touch(lp[J], engB[J]).sum(1); F["eng_res"] = touch(hp[J], engS[J]).sum(1)
    sm_cur = (body > 0) & (bp > 0) & (body < 0.5 * bp)
    sm_prev = (body > 0) & (bp > 0) & (bp < 0.5 * body)
    za = np.where(sm_cur, np.where(c < o, c, l), np.where(cp < op, cp, lp))
    zb = np.where(sm_cur, np.where(c < o, h, c), np.where(cp < op, hp, cp))
    isz = sm_cur | sm_prev
    inz = isz[J] & (za[J] - tol[:, None] <= p[:, None]) & (p[:, None] <= zb[J] + tol[:, None])
    F["inout"] = inz.sum(1)
    colchg = (g != 0) & (gp != 0) & (g != gp)
    F["color"] = touch(o[J], colchg[J]).sum(1)
    uw = (h - np.maximum(o, c)) / np.maximum(rng, 1e-12); lw = (np.minimum(o, c) - l) / np.maximum(rng, 1e-12)
    bigr = rng[J] >= sd[I][:, None]
    F["wick_res"] = ((np.abs(h[J] - p[:, None]) <= 2 * tol[:, None]) & (uw[J] >= 0.5) & bigr).sum(1)
    F["wick_sup"] = ((np.abs(l[J] - p[:, None]) <= 2 * tol[:, None]) & (lw[J] >= 0.5) & bigr).sum(1)
    s_sup = np.zeros(len(I)); s_res = np.zeros(len(I))
    for sec in (900, 1800, 3600):
        b = grid // sec * sec
        gh = pd.Series(h).groupby(b).max(); gl = pd.Series(l).groupby(b).min()
        bt, bh, bl = gh.index.to_numpy(), gh.to_numpy(), gl.to_numpy()
        k1 = np.searchsorted(bt, grid[I] // sec * sec)
        N = 86400 // sec
        K = k1[:, None] + np.arange(-N, 0)[None, :]
        Kc = np.clip(K, 0, len(bt) - 1)
        ok = (K >= 0) & ((bt[Kc] + sec) <= (grid[I] - 300)[:, None])
        s_res += touch(bh[Kc], ok).sum(1); s_sup += touch(bl[Kc], ok).sum(1)
    F["scl_sup"], F["scl_res"] = s_sup, s_res
    step = 50 * pip
    F["round_dist"] = np.abs(p - np.round(p / step) * step) / sd[I]
    s = pd.Series(c, index=grid)
    up = np.zeros(len(I)); dn = np.zeros(len(I))
    for sec in (300, 900, 1800, 3600, 14400):
        gg = s.groupby(s.index // sec * sec).last()
        e20, e50 = gg.ewm(span=20, adjust=False).mean().to_numpy(), gg.ewm(span=50, adjust=False).mean().to_numpy()
        k = np.maximum(np.searchsorted(gg.index.to_numpy(), grid[I] // sec * sec) - 1, 0)
        f, sl = e20[k] * 20 / 21 + p / 21, e50[k] * 50 / 51 + p / 51
        if sec in (300, 3600, 14400):
            F[f"trend{sec // 60}m"] = np.sign(f - sl)
        up += (p > f) & (f > sl); dn += (p < f) & (f < sl)
    F["htf_bias"] = np.where((up >= 3) & (up > dn), 1, np.where((dn >= 3) & (dn > up), -1, 0))
    F["came"] = came

    def d_role(sup, res):
        return np.where((sup > 0) & (came <= 0), 1, 0) + np.where((res > 0) & (came >= 0), -1, 0)
    F["pa_half"] = d_role(F["half_sup"], F["half_res"])
    F["pa_eng"] = d_role(F["eng_sup"], F["eng_res"])
    F["pa_scl"] = d_role(F["scl_sup"], F["scl_res"])
    F["pa_wick"] = d_role(F["wick_sup"] >= 3, F["wick_res"] >= 3)
    F["pa_inout"] = np.where(F["inout"] > 0, -came, 0)
    F["pa_color"] = np.where(F["color"] > 0, -came, 0)
    F["pa_vote"] = sum(F[k] for k in ("pa_half", "pa_eng", "pa_scl", "pa_wick", "pa_inout", "pa_color"))
    return pd.DataFrame({(k if k.startswith("pa_") else "lv_" + k): np.asarray(v, float) for k, v in F.items()})


def atoms(D):
    """The 39 small rule pieces (combo2.py), +1 up / -1 down / 0 none, as columns a_<name>."""
    col = lambda n: np.nan_to_num(D[n].to_numpy(float))   # noqa: E731
    z = col("bb_z"); gz = np.sign(z); rsi = col("rsi3"); hot = (rsi - 50) * gz; stch = col("stretch")
    t15, t30, c0 = col("trend15m"), col("trend30m"), col("c0_col"); p1 = D["p1"].to_numpy(float)
    came = col("lv_came"); htf = col("lv_htf_bias")
    sgn = lambda a: np.sign(a).astype(np.int8)            # noqa: E731
    A = {
        "BB1": np.where(np.abs(z) >= 3.25, -gz, 0), "BB2": np.where((np.abs(z) >= 3) & (hot >= 40), -gz, 0),
        "BB3": np.where((np.abs(z) >= 2.5) & (hot >= 35) & (stch * gz >= .2), -gz, 0),
        "BBz2.5": np.where(np.abs(z) >= 2.5, -gz, 0), "BBz2": np.where(np.abs(z) >= 2, -gz, 0),
        "RSI3 extreme": np.where(rsi >= 90, -1, np.where(rsi <= 10, 1, 0)),
        "user rule": np.where((t15 == t30) & (t15 != 0) & (np.abs(stch) < .3) & (c0 == -t15), t15, 0),
        "trend 15m=30m": np.where(t15 == t30, t15, 0), "htf bias 3of5": htf,
        "trend 1h": col("lv_trend60m"), "trend 4h": col("lv_trend240m"), "trend 5m": col("lv_trend5m"),
        "trap1": col("c0_trap"), "trap1 prev candle": col("c1_trap"),
        "trap1 + trend": np.where((col("c0_trap") != 0) & (col("c0_trap") == t15), col("c0_trap"), 0),
        "OF decrement rev": np.where((col("flow") <= -2) & (col("run") != 0), -np.sign(col("run")), 0),
        "OF increment follow": np.where((col("flow") >= 2) & (col("run") != 0), np.sign(col("run")), 0),
        "strong market follow": np.where(col("strength3") >= 6.5, c0, 0),
        "weak market reverse": np.where(col("strength3") < 4, -c0, 0),
        "pressure candle": np.where(col("c0_score") == 10, c0, 0),
        "mini zone rev": np.where(col("minizone6") >= 5, -c0, 0),
        "run3+ reverse": np.where(np.abs(col("run")) >= 3, -np.sign(col("run")), 0),
        "upper wick -> down / lower -> up": np.where(col("c0_uw") >= .5, -1, np.where(col("c0_lw") >= .5, 1, 0)),
        "wick cluster 20 (sell/buy zone)": np.where(col("upwicks20") - col("lowicks20") >= 4, -1,
                                                    np.where(col("lowicks20") - col("upwicks20") >= 4, 1, 0)),
        "PA 50% big candle": col("pa_half"), "PA engulf level": col("pa_eng"), "PA SCL 15m/30m/1h": col("pa_scl"),
        "PA wick zone": col("pa_wick"), "PA inside/outside": col("pa_inout"), "PA colour level": col("pa_color"),
        "PA round number": np.where(col("lv_round_dist") <= .5, -came, 0),
        "near 20-bar high/low rev": np.where(col("to_hi20") <= .2, -1, np.where(col("to_lo20") <= .2, 1, 0)),
        "last candle reverse": -c0, "last candle follow": c0,
        "ML1 55%": np.where(np.abs(p1 - .5) >= .05, np.sign(p1 - .5), 0),
        "ML1 58%": np.where(np.abs(p1 - .5) >= .08, np.sign(p1 - .5), 0),
        "ML1 60%": np.where(np.abs(p1 - .5) >= .10, np.sign(p1 - .5), 0),
        "catch-up 1.5": np.where(np.abs(col("f_catch")) >= 1.5, sgn(col("f_catch")), 0),
        "basis back 2": np.where(np.abs(col("f_basis")) >= 2, -sgn(col("f_basis")), 0),
    }
    for k, v in A.items():
        D["a_" + k] = np.nan_to_num(v).astype(np.int8)
    return D


def rows_at(bars, minute):
    """One input row per pair for the candle that STARTED at `minute` and has just closed.
    Returns a DataFrame with columns M, pi, pair and every model input (pairs without data are left out)."""
    global _ML1
    if _ML1 is None:
        _ML1 = Model()
    T, F, have = MF.build(bars)
    k = int(np.searchsorted(T, minute))
    out = []
    for pi, pair in enumerate(MF.PAIRS):
        if pair not in F or pair not in bars or k >= len(T) or T[k] != minute or not have[pair][k]:
            continue
        grid, o, h, l, c = _arrays(bars[pair])
        i = int(np.searchsorted(grid, minute))
        if i >= len(grid) or grid[i] != minute or i < 300:
            continue
        mc = mc_feats(grid, o, h, l, c).iloc[[i]].reset_index(drop=True)
        pa = pa_feats(grid, o, h, l, c, [i], pair)
        x1 = F[pair][k][None, :]
        f1 = pd.DataFrame(x1, columns=[f"f_{n}" for n in MF.FEATS])
        row = pd.concat([mc, f1, pa], axis=1)
        row.insert(0, "pair", pair); row.insert(0, "pi", pi); row.insert(0, "M", minute)
        row["p1"] = _ML1.p_up(x1)
        out.append(row)
    if not out:
        return pd.DataFrame()
    return atoms(pd.concat(out, ignore_index=True))


def rows_many(bars, minutes):
    """rows_at for many minutes at once (same formulas, each input computed once per pair): used to set the
    cut-offs of another price feed (yahoo_bars) from its last days. Same columns as rows_at."""
    global _ML1
    if _ML1 is None:
        _ML1 = Model()
    T, F, have = MF.build(bars)
    want = np.asarray(sorted(set(int(m) for m in minutes)))
    out = []
    for pi, pair in enumerate(MF.PAIRS):
        if pair not in F or pair not in bars or not bars[pair]:
            continue
        grid, o, h, l, c = _arrays(bars[pair])
        k = np.searchsorted(T, want)
        i = np.searchsorted(grid, want)
        ok = (k < len(T)) & (i < len(grid)) & (i >= 300)
        ok[ok] &= (T[k[ok]] == want[ok]) & (grid[i[ok]] == want[ok]) & have[pair][k[ok]]
        if not ok.any():
            continue
        k, i, m = k[ok], i[ok], want[ok]
        mc = mc_feats(grid, o, h, l, c).iloc[i].reset_index(drop=True)
        pa = pa_feats(grid, o, h, l, c, i, pair)
        x1 = F[pair][k]
        f1 = pd.DataFrame(x1, columns=[f"f_{n}" for n in MF.FEATS])
        row = pd.concat([mc, f1, pa], axis=1)
        row.insert(0, "pair", pair); row.insert(0, "pi", pi); row.insert(0, "M", m)
        row["p1"] = _ML1.p_up(x1)
        out.append(row)
    if not out:
        return pd.DataFrame()
    return atoms(pd.concat(out, ignore_index=True))
