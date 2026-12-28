"""Quotex prices from the users' own browsers (user, 2026-12-24: "২-৩ জনে মিলিয়ে তারপরে করবা").

The Chrome extension reads the live prices the user's own Quotex page receives and posts them here. The
server never logs in to Quotex for these prices, so Cloudflare and expiring tokens do not matter.

Fewer requests: each pair is given to at most SOURCES_PER_PAIR browsers (3). Of those, one is the primary:
its ticks go into ml_live (the six-model signal); the others are checks. A tick is used only when
  - its pair is one of the 20 real pairs and its time is within MAX_SKEW of our clock,
  - it is within PEER_TOL of the other browsers' latest prices for that pair (when there are others), and
  - it is within ANCHOR_TOL of the free market price (fast_feed: TrueFX / Yahoo) when that is fresh.
A browser whose prices keep failing those checks is dropped for BAN_SECONDS. When the primary goes quiet
(FAILOVER seconds), the next browser takes over. Browsers that stop posting are forgotten after GONE seconds
and their pairs are handed to others.

History (user, 2026-12-28): live ticks alone leave a hole for every hour nobody had the extension open, and a
signal from holed candles is worthless. So the server asks a browser for the missing 1-minute candles, one block
of 200 at a time ("hist" in the answer); the browser loads them from its own Quotex page, as the chart does when
scrolled back, and posts them ("candles"). One pair is completed after the other, newest block first. Until a
pair is complete, history_ok() is False and it stays on Yahoo's prices.
"""
import os
import statistics
import threading
import time

PEER_TOL = float(os.environ.get("CROWD_PEER_TOL", "0.0005"))      # 0.05 % between browsers (same Quotex feed)
ANCHOR_TOL = float(os.environ.get("CROWD_ANCHOR_TOL", "0.004"))   # 0.4 % from TrueFX / Yahoo (Quotex runs its own quote)
SOURCES_PER_PAIR = int(os.environ.get("CROWD_SOURCES", "3"))
FRESH = 6           # seconds: a browser's latest price counts as a check this long
FAILOVER = 4        # seconds without a tick from the primary -> the next browser feeds the signal
GONE = 25           # seconds without a post -> the browser is forgotten
MAX_SKEW = 90       # seconds between a tick's time and ours
MAX_TICKS = 2000    # per post
MAX_PER_IP = 6      # browsers counted per IP address
BAN_SECONDS = 3600

_lock = threading.Lock()
_clients = {}       # cid -> {"ip", "seen", "good", "bad", "pairs": [..]}
_assign = {}        # pair -> [cid, ...] in order; [0] is the primary
_latest = {}        # (cid, pair) -> (tick time, price, our time)
_banned = {}        # cid -> until
_fed = {}           # pair -> our time of the last tick handed to ml_live
status = {"posts": 0, "ticks_used": 0, "ticks_dropped": 0, "bans": 0, "candles": 0}

HIST_DAYS = 7.3     # days of candles a pair needs (ml_six.MIN_DAYS = 7, plus a margin)
BLOCK = 200 * 60    # the history is checked in blocks of this many seconds. Quotex answers ~49 candles at a time
                    # (seen live 2026-12-28), so one block takes several requests, from its end backwards
HIST_EVERY = 0.9    # seconds between two requests to the same browser
HIST_LEASE = 25     # seconds a browser has to answer before the block is asked again
RECENT = 620 * 60   # the newest candles the models read minute by minute
FULL = 0.9          # a block with this share of its candles is complete
_asked = {}         # (pair, block) -> (cid, our time)
_miss = {}          # pair -> [requests in a row without an answer, our time of the last]
_empty = {}         # (pair, block) -> our time: Quotex answered and has no more (holiday, quiet pair)
_full = set()       # (pair, block) found complete once
_below = {}         # (pair, block) -> only minutes before this one are still to be asked for
_todo = {}          # pair -> (our time, [blocks still missing])
_yahoo = None       # yahoo_bars.closes: what the candles are checked against
_server_feed = None # () -> True while the server's own Quotex login feeds the prices

_pairs = []
_add_tick = None     # ml_live.add_tick
_anchor = None       # fast_feed.live


def start(pairs, add_tick, anchor=None, yahoo=None, server_feed=None):
    global _pairs, _add_tick, _anchor, _yahoo, _server_feed
    import ml_live
    _pairs, _add_tick, _anchor, _yahoo, _server_feed = list(pairs), add_tick, anchor, yahoo, server_feed
    ml_live.history_ok = history_ok


def _open_minute(m):
    """Forex week in UTC: closed from Friday 22:00 to Sunday 22:00."""
    d, h = (m // 86400 + 3) % 7, m % 86400 // 3600
    return not (d == 5 or (d == 4 and h >= 22) or (d == 6 and h < 22))


def missing(pair, now):
    """Blocks (start times, newest first) whose candles are not complete. The running block counts up to 3 min ago."""
    got = _todo.get(pair)
    if got and now - got[0] < 5:
        return got[1]
    import ml_live
    end, out = int(now) // 60 * 60 - 180, []
    b = end // BLOCK * BLOCK
    while b + BLOCK > now - HIST_DAYS * 86400:
        hi = min(b + BLOCK, end)
        if (pair, b) in _full:
            b -= BLOCK
            continue
        want = sum(1 for m in range(b, hi, 60) if _open_minute(m))
        tried = _empty.get((pair, b))
        if want >= 5 and ml_live.count(pair, b, hi) < FULL * want and not (
                tried and (b + BLOCK <= tried or now - tried < 600)):
            out.append(b)
        elif hi == b + BLOCK and not tried:
            _full.add((pair, b))
        b -= BLOCK
    _todo[pair] = (now, out)
    return out


def history_ok(pair, now):
    if _server_feed and _server_feed():
        return True          # the server's own login loads the whole history itself
    if missing(pair, now):
        return False
    # Asked for everything; an empty answer must not pass as complete, so count what is really there.
    import ml_live
    end = int(now) // 60 * 60 - 180
    for back, share in ((RECENT, 0.85), (int(HIST_DAYS * 86400), 0.7)):    # 0.7: a bank holiday may be missing
        lo = (end - back) // 60 * 60
        want = sum(1 for m in range(lo, end, 60) if _open_minute(m))
        if ml_live.count(pair, lo, end) < share * want:
            return False
    return True


def _next_block(cid, now):
    """[pair, end time] this browser should load now, or None."""
    me = _clients[cid]
    if now - me.get("hist", 0) < HIST_EVERY:
        return None
    import ml_live
    for p in sorted(me["pairs"], key=lambda q: len(missing(q, now))):    # nearly complete pairs first
        if _assign.get(p, [None])[0] != cid:      # one browser per pair is enough
            continue
        n, at = _miss.get(p, (0, 0))
        if n >= 4 and now - at < 300:             # this pair gets no answers: the next ones must not wait for it
            continue
        for b in missing(p, now):
            a = _asked.get((p, b))
            if a and now - a[1] < HIST_LEASE:
                continue
            _miss[p] = (n + 1, now)               # cleared by any answer
            top = min(b + BLOCK, int(now) // 60 * 60 - 60, _below.get((p, b), b + BLOCK))
            gap = ml_live.last_gap(p, b, top, _open_minute)
            if gap is None:                       # nothing older to ask for in this block
                _done(p, b, now)
                continue
            _asked[(p, b)] = (cid, now)
            me["hist"] = now
            return [p, gap + 60]
    return None


def _done(pair, b, now):
    """Everything Quotex has of this block was asked for: what is still missing it does not have."""
    _empty[(pair, b)] = now
    _below.pop((pair, b), None)
    _todo.pop(pair, None)


def _add_candles(cid, pair, end, rows, now):
    """One answered block: rows [[time, open, close, high, low], ...] as Quotex sends them."""
    import ml_live
    b = (int(end) - 1) // BLOCK * BLOCK
    a = _asked.get((pair, b))
    if not a or a[0] != cid:                      # only what we asked this browser for
        return "not asked"
    good = {}
    for r in rows[:400]:
        try:
            t, o, c, h, l = (float(x) for x in r[:5])
        except (TypeError, ValueError):
            continue
        if t % 60 or not b - BLOCK <= t < min(b + BLOCK, int(now) // 60 * 60) or l <= 0 or h / l > 1.03:
            continue
        good[int(t)] = [o, max(h, o, c), min(l, o, c), c]
    if good:
        ref = _yahoo(pair, list(good)) if _yahoo else {}
        gap = [abs(good[m][3] - ref[m]) / ref[m] for m in good if m in ref]
        if len(gap) >= 5 and statistics.median(gap) > ANCHOR_TOL:
            _clients[cid]["bad"] += 40            # made-up prices: this browser is dropped
            return "anchor"
        ml_live.add_history(pair, good, now)
    _asked.pop((pair, b), None)
    _miss.pop(pair, None)
    first = min(good) if good else end
    if first < end and first > b:
        _below[(pair, b)] = first                 # a part of the block: go on before its oldest candle
        _todo.pop(pair, None)
    else:
        _done(pair, b, now)
    status["candles"] += len(good)
    return "ok"


def enabled():
    return bool(_pairs) and _add_tick is not None


def _forget_gone(now):
    for cid in [c for c, v in _clients.items() if now - v["seen"] > GONE]:
        del _clients[cid]
    for cid in [c for c, u in _banned.items() if u < now]:
        del _banned[cid]
    for key in [k for k in _latest if k[0] not in _clients]:
        del _latest[key]
    for p, lst in _assign.items():
        _assign[p] = [c for c in lst if c in _clients and c not in _banned]


def _fill():
    """Give every pair up to SOURCES_PER_PAIR browsers, the least loaded first."""
    load = {c: 0 for c in _clients if c not in _banned}
    for lst in _assign.values():
        for c in lst:
            load[c] = load.get(c, 0) + 1
    for p in _pairs:
        lst = _assign.setdefault(p, [])
        while len(lst) < SOURCES_PER_PAIR:
            free = [c for c in load if c not in lst]
            if not free:
                break
            c = min(free, key=lambda k: (load[k], -_clients[k]["good"]))
            lst.append(c)
            load[c] += 1
    for c, v in _clients.items():
        v["pairs"] = [p for p in _pairs if c in _assign.get(p, ())]


def _primary(pair, now):
    """The browser whose ticks feed the signal: the first one in the list that sent a tick lately."""
    for c in _assign.get(pair, ()):
        got = _latest.get((c, pair))
        if got and now - got[2] <= FAILOVER:
            return c
    return None


def _anchor_ok(pair, price):
    if _anchor is None:
        return True
    try:
        got = _anchor(pair, 30)
    except Exception:
        return True
    if not got:
        return True
    ref = got[0]
    return abs(price - ref) <= ANCHOR_TOL * ref


def _check(cid, pair, price, now):
    """'ok', or why the tick is not used."""
    others = [v[1] for (c, p), v in _latest.items() if p == pair and c != cid and now - v[2] <= FRESH]
    if others:
        med = statistics.median(others)
        if abs(price - med) > PEER_TOL * med:
            # Blame this browser only when the others are believable: two or more, or one the market backs.
            if len(others) >= 2 or _anchor_ok(pair, others[0]):
                return "peer"
    if not _anchor_ok(pair, price):
        return "anchor"
    return "ok"


def post(cid, ip, ticks, candles=None):
    """One post from a browser. Returns {"pairs": [...]} - the pairs this browser should follow - and maybe
    "hist": [pair, end time], the block of candles it should load next."""
    now = time.time()
    cid = str(cid or "")[:40]
    if len(cid) < 8:
        return {"error": "id"}
    with _lock:
        status["posts"] += 1
        _forget_gone(now)
        if cid in _banned:
            return {"pairs": [], "wait": int(_banned[cid] - now)}
        if cid not in _clients:
            if sum(1 for v in _clients.values() if v["ip"] == ip) >= MAX_PER_IP:
                return {"pairs": []}
            _clients[cid] = {"ip": ip, "seen": now, "good": 0, "bad": 0, "pairs": []}
        me = _clients[cid]
        me["seen"] = now
        _fill()
        mine = set(me["pairs"])
        for item in (candles or [])[:3]:
            try:
                pair, end, rows = str(item[0]), float(item[1]), list(item[2])
                if pair in mine:
                    _add_candles(cid, pair, end, rows, now)
            except (TypeError, ValueError, IndexError):
                continue
        feed = []
        for tk in (ticks or [])[:MAX_TICKS]:
            try:
                pair, t, price = str(tk[0]), float(tk[1]), float(tk[2])
            except (TypeError, ValueError, IndexError):
                continue
            if t > 1e11:
                t /= 1000
            if pair not in mine or price <= 0 or abs(t - now) > MAX_SKEW:
                continue
            if _check(cid, pair, price, now) != "ok":
                me["bad"] += 1
                status["ticks_dropped"] += 1
                continue
            me["good"] += 1
            prev = _latest.get((cid, pair))
            if prev is None or t >= prev[0]:
                _latest[(cid, pair)] = (t, price, now)
            feed.append((pair, t, price))
        if me["bad"] > 30 and me["bad"] > me["good"] * 0.2:
            _banned[cid] = now + BAN_SECONDS
            status["bans"] += 1
            _forget_gone(now)
            return {"pairs": [], "wait": BAN_SECONDS}
        used = [(p, t, pr) for p, t, pr in feed if _primary(p, now) == cid]
        for p, _, _ in used:
            _fed[p] = now
        status["ticks_used"] += len(used)
        pairs = list(me["pairs"])
        hist = _next_block(cid, now)
        left = sum(1 for p in pairs if missing(p, now))
    for p, t, pr in used:               # outside our lock: ml_live has its own
        _add_tick(p, t, pr)
    return {"pairs": pairs, "hist": hist, "filling": left}


def info():
    """For /api/feed/status: counts only, no addresses."""
    now = time.time()
    with _lock:
        _forget_gone(now)
        per = {p: {"sources": len(_assign.get(p, ())),
                   "fed_ago": round(now - _fed[p], 1) if p in _fed else None,
                   "missing": len(missing(p, now))} for p in _pairs}
        return {"browsers": len(_clients), "banned": len(_banned), "pairs": per, **status}
