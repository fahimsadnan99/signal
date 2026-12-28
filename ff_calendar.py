"""Forex Factory calendar: market holidays and red (high-impact) news (user, 2026-12-22).

* Holiday: a day is "market off" only when Forex Factory lists a bank holiday for BOTH London and
  New York (GBP and USD). If either one is open, signals run as usual (user, 2026-12-28). Extra off days by hand: OFF_DATES=2027-01-02,...
* Red news: from 20 minutes before to 20 minutes after a high-impact event the page shows a
  warning not to trade. Signals still come (user: do not switch them off, only warn).

The free weekly feed is read about once a day (the user: once a day or even once a week is
enough; the feed also answers 429 to frequent reads). What was seen is kept in
data/ff_calendar.json, so a restart does not read it again.
"""
import json
import os
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

FEED = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
SESSIONS = {"GBP": "লন্ডন", "USD": "নিউ ইয়র্ক"}   # holidays: the two sessions this site trades
FILE = Path(__file__).parent / "data" / "ff_calendar.json"
REFRESH = 24 * 3600      # read the feed once a day
RETRY = 30 * 60          # after a failed read (429 etc.)
NEWS_BEFORE = NEWS_AFTER = 20 * 60
KEEP_DAYS = 60

_lock = threading.Lock()
_state = {"fetched": 0, "holidays": {}, "events": []}   # events: high-impact only
VERSION = 2              # 2: events carry forecast / previous (an older saved file is read again once)
_status = {"error": None}
MANUAL = {d.strip() for d in os.environ.get("OFF_DATES", "").split(",") if d.strip()}


def _load():
    try:
        _state.update(json.loads(FILE.read_text(encoding="utf-8")))
        if _state.get("v") != VERSION:
            _state["fetched"] = 0
    except (FileNotFoundError, ValueError):
        pass


def _save():
    FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(FILE)


def _fetch():
    req = urllib.request.Request(FEED, headers={"User-Agent": "Mozilla/5.0 (signal-site)"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        items = json.loads(resp.read().decode("utf-8"))
    hol, news = {}, []
    for e in items:
        cur, date = e.get("country"), str(e.get("date", ""))
        if e.get("impact") == "Holiday" and cur in SESSIONS and len(date) >= 10:
            hol.setdefault(date[:10], []).append(f"{cur} {e.get('title', 'Holiday')}")   # feed's own (NY) date
        elif e.get("impact") == "High":
            try:
                t = int(datetime.fromisoformat(date).timestamp())
            except ValueError:
                continue
            news.append({"t": t, "cur": cur, "title": e.get("title", ""),     # forecast / previous: the news signal (news_view)
                         "forecast": str(e.get("forecast") or ""), "previous": str(e.get("previous") or "")})
    return hol, news


def _merge(hol, news):
    now = time.time()
    with _lock:
        _state["holidays"].update(hol)
        cut = time.strftime("%Y-%m-%d", time.gmtime(now - KEEP_DAYS * 86400))
        _state["holidays"] = {d: v for d, v in _state["holidays"].items() if d >= cut}
        if news:   # the feed is this week's full list: it replaces what we had for those days
            lo, hi = min(n["t"] for n in news), max(n["t"] for n in news)
            old = [n for n in _state["events"] if not (lo - 86400 <= n["t"] <= hi + 86400) and n["t"] > now - 14 * 86400]
            _state["events"] = sorted(old + news, key=lambda n: n["t"])
        _state["fetched"] = now
        _state["v"] = VERSION
        _save()


def _loop():
    while True:
        wait = max(60, _state.get("fetched", 0) + REFRESH - time.time())
        if wait <= 60:
            try:
                _merge(*_fetch())
                _status["error"] = None
                wait = REFRESH
            except Exception as exc:   # never let it die; keep what we already know
                _status["error"] = str(exc)[:120]
                wait = RETRY
        time.sleep(wait)


def start():
    _load()
    threading.Thread(target=_loop, daemon=True).start()


def off(day):
    """Why `day` ("YYYY-MM-DD", Bangladesh date) is a market holiday, or None.
    Only when London AND New York are both closed (user, 2026-12-28); one of them open = a normal day."""
    if day in MANUAL:
        return {"why": ["manual"], "sessions": list(SESSIONS.values())}
    with _lock:
        why = _state["holidays"].get(day)
    if not why or not all(any(w.startswith(cur + " ") for w in why) for cur in SESSIONS):
        return None
    return {"why": why, "sessions": list(SESSIONS.values())}


def news(now, ahead=24 * 3600):
    """Red news from NEWS_AFTER ago to `ahead` from now (the page works out the warning itself)."""
    with _lock:
        return [dict(n) for n in _state["events"] if now - NEWS_AFTER - 600 <= n["t"] <= now + ahead]


def status():
    return {"fetched": _state.get("fetched") or None, "error": _status["error"]}
