"""Six-model signal (user, 2026-12-24): ML4 ML8 ML5 ML7 ML11 ML6 replace the ML1 signal; ML1 is no longer a
signal of its own (its output is still one input inside these models, as in training).

Flow: right after a 1-minute candle closes, the six models read the FINISHED candle of the 20 live pairs
(Quotex's own prices, kept by ml_live) and every pair that at least one model fires on becomes a signal for
the candle that has just started. Best model first (user's order): ML4 > ML8 > ML5 > ML7 > ML11 > ML6; inside
one model the more confident pair first. Two models never gave opposite directions on the same pair in the
test; if they ever do, the vote sum decides and a tie gives no signal.

Walk-forward test on Quotex candles (20 pairs, 14:00-24:00 BD, 12 test days, entry at the close):
  ~120 signals/day, first trade 57.7%, with 1 MTG 77.8% (first 6 days 55.6%, last 6 days 59.6%).
  The final models (trained on all 22 days) gave ~106/day on average (median 96, 54-230).
  Entry a few seconds after the close (the time to compute and show it) is not in that test: it costs some.

Models: models/six_2026-12-24.joblib (scikit-learn 1.9.1, joblib), inputs six_features.py.
Needs KEEP_DAYS (default 10) of Quotex 1-minute candles: the 4-hour trend inputs read that far back.
"""
import os
import threading
import time

import numpy as np

import ml_live

try:
    import yahoo_bars   # fallback feed for pairs without Quotex prices (user, 2026-12-24), lower accuracy
except ImportError:
    yahoo_bars = None

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL_FILE = os.path.join(HERE, "models", "six_2026-12-24.joblib")
ORDER = ["ML4", "ML8", "ML5", "ML7", "ML11", "ML6"]          # best first (user, 2026-12-24)
# strictness of each model: about how many signals a day it alone gives (cut-offs saved in the model file)
LEVELS = {"ML4": 40, "ML8": 10, "ML5": 10, "ML7": 40, "ML11": 40, "ML6": 20}
HISTORY_DAYS = ml_live.KEEP_DAYS
MIN_DAYS = float(os.environ.get("SIX_MIN_DAYS", "7"))       # a pair with less history is not used
MAX_PER_MIN = int(os.environ.get("SIX_MAX_PER_MIN", "0"))   # 0 = every signal of the minute

# Yahoo candles make the models far more sure of themselves (with Quotex's cut-offs: ~4250 signals a day), so
# the Yahoo feed has its own cut-offs: the same signals a day on Yahoo's last CAL_DAYS days (re-set every
# CAL_EVERY). Until the first calibration: the cut-offs of the last day of the walk-forward test.
YAHOO_CUTS_START = {"ML4": 0.2370, "ML8": 0.0719, "ML5": 0.2820, "ML7": 0.0812, "ML11": 0.3546, "ML6": 0.2581}
CAL_DAYS = 5
CAL_EVERY = 6 * 3600
_ycal = {"cuts": None, "at": 0.0, "days": 0, "running": False, "error": None}

_pack = None
_load_lock = threading.Lock()
status = {"model": os.path.exists(MODEL_FILE), "error": None, "last": None, "seconds": None}


def _load():
    global _pack
    with _load_lock:
        if _pack is None:
            import joblib                      # scikit-learn must be installed for the models inside
            _pack = joblib.load(MODEL_FILE)
    return _pack


def available():
    if not status["model"]:
        return False
    try:
        _load()
        return True
    except Exception as exc:                   # scikit-learn missing or a different version
        status["error"] = f"model: {str(exc)[:120]}"
        status["model"] = False
        return False


def ready_pairs(now, allowed):
    return [p for p in ml_live.PAIRS if p in allowed and ml_live.tick_fresh(p)
            and ml_live.days_of_history(p, now) >= MIN_DAYS
            and (ml_live.history_ok is None or ml_live.history_ok(p, now))]   # no holes (else Yahoo is used)


def yahoo_ready(minute, allowed):
    """Pairs Yahoo can give a signal for: the candle `minute` is in and the history is long enough."""
    if yahoo_bars is None:
        return []
    return [p for p in ml_live.PAIRS if p in allowed and yahoo_bars.has(p, minute)
            and yahoo_bars.days_of_history(p, minute) >= MIN_DAYS]


def yahoo_early(minute, now, allowed):
    """{pair: running candle} of the pairs Yahoo can give a signal for before `minute` has closed."""
    if yahoo_bars is None:
        return {}
    out = {}
    for p in ml_live.PAIRS:
        if p in allowed and yahoo_bars.days_of_history(p, minute) >= MIN_DAYS:
            bar = yahoo_bars.running(p, minute, now)
            if bar:
                out[p] = bar
    return out


def _calibrate():
    """Yahoo cut-offs: per model the confidence that gives LEVELS[k] signals a day on Yahoo's last CAL_DAYS
    days (signal hours 14:00-24:00 BD = 08:00-18:00 UTC)."""
    import six_features as FE
    try:
        pack = _load()
        today = int(time.time()) // 86400 * 86400
        lo = today - int((HISTORY_DAYS + CAL_DAYS + 1) * 86400)
        bars = yahoo_bars.snapshot(lo, today)
        mins = [d + 60 * j for d in range(today - CAL_DAYS * 86400, today, 86400) for j in range(8 * 60, 18 * 60)]
        R = FE.rows_many(bars, mins)
        days = len(set((R["M"] // 86400).tolist())) if not R.empty else 0
        if days < 2:
            raise ValueError(f"only {days} days of Yahoo candles")
        cuts = {}
        for k in ORDER:
            m = pack["models"][k]
            e = np.sort(np.abs(m["model"].predict_proba(R[m["cols"]].to_numpy(float))[:, 1] - .5))[::-1]
            cuts[k] = float(e[min(len(e) - 1, LEVELS[k] * days)])
        _ycal.update(cuts=cuts, at=time.time(), days=days, error=None)
    except Exception as exc:
        _ycal.update(error=str(exc)[:120], at=time.time())
    finally:
        _ycal["running"] = False


def yahoo_cuts():
    if yahoo_bars is not None and not _ycal["running"] and time.time() - _ycal["at"] > CAL_EVERY:
        _ycal["running"] = True
        threading.Thread(target=_calibrate, name="six-yahoo-cal", daemon=True).start()
    return _ycal["cuts"] or YAHOO_CUTS_START


def pick(minute, allowed, feed="quotex", live=None):
    """Signals for the candle that starts at minute + 60, from the candle `minute`: finished, or as far as it
    has run (second 50: Quotex's running candle is in ml_live, Yahoo's comes in `live` = yahoo_early()).
    feed "quotex": Quotex's candles (ml_live); "yahoo": Yahoo's candles with Yahoo's cut-offs (fallback).
    Returns [{pair, dir, best, models, conf, rank, feed}] best first."""
    import six_features as FE
    pack = _load()
    t0 = time.time()
    if feed == "yahoo":
        use = set(yahoo_ready(minute, allowed)) if live is None else set(live)
        cuts = yahoo_cuts()
    else:
        use = set(ready_pairs(minute + 60, allowed))
        cuts = None
    if not use:
        return []
    lo = minute - int(HISTORY_DAYS * 86400)
    bars = yahoo_bars.snapshot(lo, minute) if feed == "yahoo" else ml_live.snapshot(lo, minute)
    for p, bar in (live or {}).items():
        bars.setdefault(p, {})[minute] = bar
    try:
        R = FE.rows_at(bars, minute)
    except Exception as exc:                   # never let a bad candle stop the server
        status["error"] = f"inputs: {str(exc)[:120]}"
        return []
    if R.empty:
        return []
    R = R[R["pair"].isin(use)].reset_index(drop=True)
    if R.empty:
        return []
    fire, conf = {}, {}
    for k in ORDER:
        m = pack["models"][k]
        p = m["model"].predict_proba(R[m["cols"]].to_numpy(float))[:, 1]
        conf[k] = np.abs(p - .5)
        cut = cuts[k] if cuts else m["cuts"][LEVELS[k]]
        fire[k] = np.where(conf[k] >= cut, np.where(p > .5, 1, -1), 0)
    out = []
    for i, pair in enumerate(R["pair"]):
        s = sum(int(fire[k][i]) for k in ORDER)
        if s == 0:
            continue
        who = [k for k in ORDER if fire[k][i] == np.sign(s)]
        out.append({"pair": pair, "dir": "up" if s > 0 else "down", "best": who[0], "models": who,
                    "conf": round(float(conf[who[0]][i]) + .5, 3), "rank": ORDER.index(who[0]), "feed": feed})
    out.sort(key=lambda d: (d["rank"], -d["conf"]))
    status.update(error=None, last=int(minute), seconds=round(time.time() - t0, 2))
    return out[:MAX_PER_MIN] if MAX_PER_MIN else out


def info(now=None):
    now = now or time.time()
    return {"model": status["model"], "models": ORDER, "levels": LEVELS, "minDays": MIN_DAYS,
            "ready": len(ready_pairs(now, set(ml_live.PAIRS))), "error": status["error"],
            "lastMinute": status["last"], "seconds": status["seconds"],
            "yahoo": None if yahoo_bars is None else {
                "ready": len(yahoo_ready((int(now) // 60 - 1) * 60, set(ml_live.PAIRS))),
                "calibrated": bool(_ycal["cuts"]), "calDays": _ycal["days"], "calError": _ycal["error"]}}
