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
status = {"posts": 0, "ticks_used": 0, "ticks_dropped": 0, "bans": 0}

_pairs = []
_add_tick = None     # ml_live.add_tick
_anchor = None       # fast_feed.live


def start(pairs, add_tick, anchor=None):
    global _pairs, _add_tick, _anchor
    _pairs, _add_tick, _anchor = list(pairs), add_tick, anchor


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


def post(cid, ip, ticks):
    """One post from a browser. Returns {"pairs": [...]} - the pairs this browser should follow."""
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
    for p, t, pr in used:               # outside our lock: ml_live has its own
        _add_tick(p, t, pr)
    return {"pairs": pairs}


def info():
    """For /api/feed/status: counts only, no addresses."""
    now = time.time()
    with _lock:
        _forget_gone(now)
        per = {p: {"sources": len(_assign.get(p, ())),
                   "fed_ago": round(now - _fed[p], 1) if p in _fed else None} for p in _pairs}
        return {"browsers": len(_clients), "banned": len(_banned), "pairs": per, **status}
