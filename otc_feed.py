"""
Quotex OTC prices for the signal server (optional).

Uses the UNOFFICIAL pyquotex library (https://github.com/cleitonleonel/pyquotex). It logs in
with a Quotex account, so it is only switched on when both of these environment variables are set:

    QUOTEX_EMAIL      the account e-mail
    QUOTEX_PASSWORD   the account password

Optional:
    OTC_PAIRS         comma list, e.g. "EURUSD,GBPUSD,USDJPY" (default: DEFAULT_PAIRS below)
    QUOTEX_PROXY      http://user:pass@host:port - send the login AND the price websocket through this proxy
                      (a residential proxy: Cloudflare blocks datacenter IPs such as the VPS's own)

Unofficial = against Quotex's terms, may stop working when Quotex changes its site, and too many
requests can get the account blocked. Requests are kept low on purpose: 1-minute candles twice a
minute per pair, the bigger timeframes every 5 minutes to 4 hours.

OTC prices are made by the broker, not the real market: the signal rule was tested on real-market
data only.
"""

import asyncio
import os
import threading
import time
from pathlib import Path

EMAIL = os.environ.get("QUOTEX_EMAIL", "").strip()
PASSWORD = os.environ.get("QUOTEX_PASSWORD", "")
DEFAULT_PAIRS = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF",
                 "EURGBP", "EURJPY", "GBPJPY", "AUDCAD"]
PAIRS = [p.strip().upper() for p in os.environ.get("OTC_PAIRS", "").split(",") if p.strip()] or DEFAULT_PAIRS
SUFFIX = "_otc"
DATA_DIR = Path(__file__).parent / "data" / "quotex"   # pyquotex keeps its login session here (git-ignored)

# timeframe -> (period seconds, history seconds, refresh every N seconds). 1m is refreshed on minute marks.
TFS = {
    "1m":  (60,    3 * 3600,    None),
    "5m":  (300,   12 * 3600,   300),
    "15m": (900,   4 * 86400,   900),
    "1h":  (3600,  16 * 86400,  1800),
    "4h":  (14400, 46 * 86400,  3600),
    "1d":  (86400, 150 * 86400, 4 * 3600),
}
ONE_MIN_MARKS = (1.0, 40.0)   # seconds of the minute: results right after the close, signals before the lock at :50
BIG_TF_WINDOW = (5, 35)       # bigger timeframes are fetched only in this part of the minute
PAUSE = 0.35                  # seconds between two requests
ASSET_CHECK_EVERY = 1800
REAL_CHECK_EVERY = 300        # live (non-OTC) Quotex markets open and close during the day: check every 5 min
LIVE_TTL = 15                 # a live tick older than this is not used

_lock = threading.Lock()
_rows = {}        # pair_id -> {tf: {bucket_start: [o, h, l, c]}}
_fetched = {}     # pair_id -> {tf: fetched_at}
_live = {}        # pair_id -> (time, price)
_open = []        # pair ids found open on Quotex
_real_watch = []  # real-market pairs (no _otc) to check on Quotex (set by server.py)
_real_open = {}   # pair -> (checked_at, is_open) for Quotex's LIVE market of that pair
_ml_pairs = []    # live (non-OTC) pairs whose every tick goes to the ML signal engine (ml_live)
HOST = os.environ.get("QUOTEX_HOST", "market-qx.info").strip()   # quotex.com now redirects here
PROXY = os.environ.get("QUOTEX_PROXY", "").strip()


def _use_proxy():
    """pyquotex keeps its `proxies` setting but never hands it to its HTTP/websocket client (Browser),
    so set it on every Browser it makes: the login page, the settings calls and the price websocket
    all share that client."""
    if not PROXY:
        return
    from pyquotex.network import navigator
    if getattr(navigator.Browser, "_proxy_patched", False):
        return
    orig = navigator.Browser.__init__

    every = {k: PROXY for k in ("http", "https", "ws", "wss")}   # wss too: the websocket looks up its own scheme

    def init(self, *a, **kw):
        kw.setdefault("proxies", dict(every))
        orig(self, *a, **kw)
        if not self.proxies:
            self.proxies = dict(every)
    navigator.Browser.__init__ = init
    navigator.Browser._proxy_patched = True
_status = {"enabled": bool(EMAIL and PASSWORD), "state": "off", "error": None, "since": None}
_thread = None


def enabled():
    return _status["enabled"]


def is_otc(pair):
    return pair.endswith(SUFFIX)


def start():
    global _thread
    if not enabled():
        _status["state"] = "off"
        return
    if _thread is None:
        _thread = threading.Thread(target=lambda: asyncio.run(_main()), daemon=True, name="otc-feed")
        _thread.start()


def status():
    with _lock:
        return dict(_status, pairs=len(_open))


def watch_real(pairs):
    """Pairs whose LIVE (non-OTC) Quotex market should be checked while logged in."""
    _real_watch[:] = list(pairs)


def watch_ml(pairs):
    """Live pairs to stream tick by tick into ml_live (the ML signal), with ~12 h of history at start."""
    _ml_pairs[:] = list(pairs)


def real_open(pair):
    """True / False = Quotex's LIVE market of this pair is open / closed (OTC only); None = unknown
    (not logged in, or not checked in the last 15 minutes)."""
    with _lock:
        got = _real_open.get(pair)
    if not got or time.time() - got[0] > 900:
        return None
    return got[1]


def pairs():
    with _lock:
        return [p for p in _open if _rows.get(p, {}).get("1m")]


# ------------------------------------------------------------ reading ----

def _with_live(pair, rows):
    """1m rows with the running minute updated from the latest live tick."""
    rows = {m: list(v) for m, v in rows.items()}
    live = _live.get(pair)
    if live and time.time() - live[0] < LIVE_TTL:
        t, price = live
        cur = int(t) // 60 * 60
        if cur in rows:
            r = rows[cur]
            r[1], r[2], r[3] = max(r[1], price), min(r[2], price), price
        elif rows and cur > max(rows):
            o = rows[max(rows)][3]
            rows[cur] = [o, max(o, price), min(o, price), price]
    return rows


def series(pair):
    """{tf: (timestamps, closes)} like the Yahoo series; 1m ends with the live price."""
    with _lock:
        got = _rows.get(pair, {})
        out = {}
        for tf in TFS:
            rows = _with_live(pair, got.get("1m", {})) if tf == "1m" else got.get(tf, {})
            ts = sorted(rows)
            out[tf] = (ts, [rows[t][3] for t in ts])
    return out


def ohlc_1m(pair):
    """{minute: [o, h, l, c]} for the card chart, running minute included."""
    with _lock:
        return _with_live(pair, _rows.get(pair, {}).get("1m", {}))


def closes_for_results(pair):
    """(timestamps, closes) of fetched 1m candles, for checking results. A candle that was still
    running when it was fetched is fixed by the next fetch; the extra last stamp (the minute of the
    last fetch) only tells the checker how far the data reaches."""
    with _lock:
        rows = dict(_rows.get(pair, {}).get("1m", {}))
        at = _fetched.get(pair, {}).get("1m")
    if not rows:
        return [], []
    ts = sorted(rows)
    closes = [rows[t][3] for t in ts]
    if at:
        reach = int(at) // 60 * 60
        if reach > ts[-1]:
            ts.append(reach)
            closes.append(closes[-1])
    return ts, closes


# ----------------------------------------------------------- fetching ----

def _parse(candles, period):
    rows = {}
    for c in candles or []:
        try:
            if isinstance(c, dict):
                t, o, cl, h, l = c["time"], c["open"], c["close"], c["high"], c["low"]
            else:                      # raw row: [time, open, close, high, low]
                t, o, cl, h, l = c[:5]
            o, cl, h, l = float(o), float(cl), float(h), float(l)
            rows[int(float(t)) // period * period] = [o, max(h, o, cl), min(l, o, cl), cl]
        except (KeyError, TypeError, ValueError, IndexError):
            continue
    return rows


def _tick_price(tick):
    if isinstance(tick, dict):
        for k in ("price", "close", "value"):
            if tick.get(k) is not None:
                return tick.get("time") or tick.get("timestamp"), float(tick[k])
        return None
    if isinstance(tick, (list, tuple)) and len(tick) >= 2:   # [asset?, time, price] or [time, price]
        nums = [x for x in tick if isinstance(x, (int, float))]
        if len(nums) >= 2:
            return nums[-2], float(nums[-1])
    return None


class _Feed:
    def __init__(self, client):
        self.c = client
        self.fails = 0

    async def fetch(self, pair, tf):
        period, span, _ = TFS[tf]
        if span // period <= 199:
            got = await self.c.get_candles(pair, None, span, period)
        else:
            got = await self.c.get_historical_candles(pair, span, period, max_workers=1)
        rows = _parse(got, period)
        if not rows:
            with _lock:   # try this one again only at its next refresh time
                _fetched.setdefault(pair, {})[tf] = time.time()
            if tf == "1m":   # only missing 1m data means the connection is broken
                self.fails += 1
            return False
        if tf == "1m":
            self.fails = 0
        with _lock:
            old = _rows.setdefault(pair, {}).get(tf, {})
            if tf == "1m":   # keep a little older history if the new answer is shorter
                first = min(rows)
                rows = {**{m: v for m, v in old.items() if first - 3 * 3600 <= m < first}, **rows}
            _rows[pair][tf] = rows
            _fetched.setdefault(pair, {})[tf] = time.time()
        return True

    async def live_ticks(self, pair_ids):
        for p in pair_ids:
            try:
                ticks = await self.c.get_realtime_price(p)
            except Exception:
                continue
            got = _tick_price(ticks[-1]) if ticks else None
            if got:
                t, price = got
                t = float(t) if t else time.time()
                if t > 1e11:   # milliseconds
                    t /= 1000
                with _lock:
                    _live[p] = (min(t, time.time()), price)

    async def check_assets(self):
        found = []
        for p in PAIRS:
            asset = p + SUFFIX
            try:
                info, (_, _, is_open) = await self.c.check_asset_open(asset)
            except Exception:
                info, is_open = None, None
            if info is not None and is_open:
                found.append(asset)
            await asyncio.sleep(PAUSE)
        with _lock:
            _open[:] = found
        return found

    async def check_real(self):
        for p in list(_real_watch):
            try:
                info, (_, _, is_open) = await self.c.check_asset_open(p)
            except Exception:
                continue
            if info is not None:
                with _lock:
                    _real_open[p] = (time.time(), bool(is_open))
            await asyncio.sleep(PAUSE)


async def _session():
    from pyquotex.stable_api import Quotex   # imported here: the server runs without it when OTC is off
    _use_proxy()
    try:   # pyquotex reports a failed login page with httpx's reason_phrase, which curl_cffi lacks: show the status
        from curl_cffi.requests import Response
        if not hasattr(Response, "reason_phrase"):
            Response.reason_phrase = property(lambda r: f"HTTP {r.status_code}"
                                              + (" (Cloudflare challenge)" if r.headers.get("cf-mitigated") else ""))
    except Exception:
        pass
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        client = Quotex(email=EMAIL, password=PASSWORD, lang="en", root_path=str(DATA_DIR), host=HOST or None)
    except TypeError:                         # older pyquotex without the host setting
        client = Quotex(email=EMAIL, password=PASSWORD, lang="en", root_path=str(DATA_DIR))
    _status.update(state="connecting", error=None)
    ml_tasks, started = [], time.time()   # set before the try: a failed login must show its own error
    try:
        ok, reason = await client.connect()
        if not ok:
            raise RuntimeError(f"login failed: {reason}")
        feed = _Feed(client)
        started = time.time()
        if _ml_pairs:   # the ML signal first: every tick of the live pairs, then their history
            ml_tasks = [asyncio.create_task(_ml_pump(client)), asyncio.create_task(_ml_history(client))]
        await feed.check_real()
        last_real = time.time()
        found = await feed.check_assets()
        if not found and not _ml_pairs:
            raise RuntimeError("no open OTC pair found")
        _status.update(state="loading", error=None)
        for tf in TFS:   # first load, everything once
            for p in found:
                try:
                    await feed.fetch(p, tf)
                except Exception:
                    pass
                await asyncio.sleep(PAUSE)
        feed.fails = 0
        _status.update(state="on", since=time.time())
        last_check, done_marks = time.time(), set()
        while True:
            now = time.time()
            sec = now % 60
            minute = int(now) // 60
            mark = next((m for m in ONE_MIN_MARKS if m <= sec < m + 8 and (minute, m) not in done_marks), None)
            with _lock:
                pair_ids = list(_open)
            if mark is not None:
                done_marks = {k for k in done_marks if k[0] >= minute - 1} | {(minute, mark)}
                for p in pair_ids:
                    try:
                        await feed.fetch(p, "1m")
                    except Exception:
                        feed.fails += 1
                    await asyncio.sleep(PAUSE)
            elif BIG_TF_WINDOW[0] <= sec < BIG_TF_WINDOW[1]:
                due = [(p, tf) for tf, (_, _, every) in TFS.items() if every for p in pair_ids
                       if now - _fetched.get(p, {}).get(tf, 0) >= every]
                if due:
                    p, tf = due[0]
                    try:
                        await feed.fetch(p, tf)
                    except Exception:
                        with _lock:
                            _fetched.setdefault(p, {})[tf] = time.time()
                    await asyncio.sleep(PAUSE)
                elif now - last_real > REAL_CHECK_EVERY:
                    await feed.check_real()
                    last_real = time.time()
                elif now - last_check > ASSET_CHECK_EVERY:
                    await feed.check_assets()
                    last_check = time.time()
            await feed.live_ticks(pair_ids)
            if feed.fails >= 8:
                raise RuntimeError("Quotex stopped answering")
            for task in ml_tasks:
                if task.done() and task.exception():
                    raise RuntimeError(f"ML feed: {task.exception()}")
            if ml_tasks and _ml_stalled(started):
                raise RuntimeError("ML feed: no Quotex tick for 2 minutes")
            await asyncio.sleep(0.5)
    finally:
        for task in ml_tasks:
            task.cancel()
        try:
            await client.close()
        except Exception:
            pass


def _ml_stalled(started):
    """True when the live pairs sent no tick for 2 minutes on a weekday (London / New York hours), so the
    connection must be dead; at night and at the weekend the market itself is quiet."""
    import ml_live
    now = time.time()
    g = time.gmtime(now)
    if g.tm_wday > 4 or not 7 <= g.tm_hour < 20 or now - started < 300:
        return False
    return now - max(ml_live._seen.values() or [0]) > 120


async def _ml_pump(client):
    """Every Quotex tick of the live pairs into ml_live, ~10 times a second."""
    import ml_live
    for p in _ml_pairs:
        await client.start_candles_stream(p, 60)
        await asyncio.sleep(0.1)
    done = {}   # pair -> the last tick object handed on (ticks can share a timestamp, so not by time)
    while True:
        store = getattr(client.api, "realtime_price", None) or {}
        for p in _ml_pairs:
            ticks = list(store.get(p) or [])
            if not ticks:
                continue
            new = ticks
            for k in range(len(ticks) - 1, -1, -1):
                if ticks[k] is done.get(p):
                    new = ticks[k + 1:]
                    break
            done[p] = ticks[-1]
            for tk in new:
                try:
                    t, price = float(tk["time"]), float(tk["price"])
                except (KeyError, TypeError, ValueError):
                    continue
                ml_live.add_tick(p, t / 1000 if t > 1e11 else t, price)
        await asyncio.sleep(0.1)


async def _ml_history(client):
    """Quotex 1-minute candles per live pair: the days the six-model signal needs (ml_live.KEEP_DAYS), or only
    the gap since the copy saved on disk. 10 days take ~1.5 min a pair the first time."""
    import ml_live
    for p in _ml_pairs:
        for attempt in range(3):
            try:
                got = await client.get_historical_candles(p, ml_live.history_seconds(p, time.time()), 60, max_workers=1)
                rows = _parse(got, 60)
                if rows:
                    ml_live.add_history(p, rows, time.time())
                    break
            except Exception as exc:
                ml_live.status["error"] = f"history {p}: {str(exc)[:80]}"
            await asyncio.sleep(2)
        await asyncio.sleep(PAUSE)


async def _main():
    wait = 30
    while True:
        try:
            await _session()
        except ImportError:
            _status.update(state="error", error="pyquotex is not installed")
            return
        except Exception as exc:
            _status.update(state="error", error=str(exc)[:200])
            print(f"quotex: {str(exc)[:200]} (retry in {wait} s)", flush=True)   # shows in journalctl
        await asyncio.sleep(wait)
        wait = min(wait * 2, 600)   # slow down on repeated failures (Quotex/Cloudflare blocks fast retries)
