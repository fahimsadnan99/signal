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

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL_FILE = os.path.join(HERE, "models", "six_2026-12-24.joblib")
ORDER = ["ML4", "ML8", "ML5", "ML7", "ML11", "ML6"]          # best first (user, 2026-12-24)
# strictness of each model: about how many signals a day it alone gives (cut-offs saved in the model file)
LEVELS = {"ML4": 40, "ML8": 10, "ML5": 10, "ML7": 40, "ML11": 40, "ML6": 20}
HISTORY_DAYS = ml_live.KEEP_DAYS
MIN_DAYS = float(os.environ.get("SIX_MIN_DAYS", "7"))       # a pair with less history is not used
MAX_PER_MIN = int(os.environ.get("SIX_MAX_PER_MIN", "0"))   # 0 = every signal of the minute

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
            and ml_live.days_of_history(p, now) >= MIN_DAYS]


def pick(minute, allowed):
    """Signals for the candle that starts at minute + 60, from the finished candle `minute`.
    Returns [{pair, dir, best, models, conf, rank}] best first."""
    import six_features as FE
    pack = _load()
    t0 = time.time()
    use = set(ready_pairs(minute + 60, allowed))
    if not use:
        return []
    bars = ml_live.snapshot(minute - int(HISTORY_DAYS * 86400), minute)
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
        fire[k] = np.where(conf[k] >= m["cuts"][LEVELS[k]], np.where(p > .5, 1, -1), 0)
    out = []
    for i, pair in enumerate(R["pair"]):
        s = sum(int(fire[k][i]) for k in ORDER)
        if s == 0:
            continue
        who = [k for k in ORDER if fire[k][i] == np.sign(s)]
        out.append({"pair": pair, "dir": "up" if s > 0 else "down", "best": who[0], "models": who,
                    "conf": round(float(conf[who[0]][i]) + .5, 3), "rank": ORDER.index(who[0])})
    out.sort(key=lambda d: (d["rank"], -d["conf"]))
    status.update(error=None, last=int(minute), seconds=round(time.time() - t0, 2))
    return out[:MAX_PER_MIN] if MAX_PER_MIN else out


def info(now=None):
    now = now or time.time()
    return {"model": status["model"], "models": ORDER, "levels": LEVELS, "minDays": MIN_DAYS,
            "ready": len(ready_pairs(now, set(ml_live.PAIRS))), "error": status["error"],
            "lastMinute": status["last"], "seconds": status["seconds"]}
