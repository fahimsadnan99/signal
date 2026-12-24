"""News signal (user, 2026-12-23): 5 minutes before every red (high-impact) news the channel and the
site say which way the pairs go, e.g. "EUR/USD DOWN, USD/JPY UP". The user wants a plain call, with
no "maybe" or "not sure" on it.

How the call is made (user, 2026-12-24: "ফোরকাস্ট এবং আগের মান ... এছাড়াও ইন্টারনেট থেকে ... অধিকাংশ মানুষ
কি বলছে ... ফোরকাস্ট এর সাথে মিলিয়ে সিগন্যালটা দিবা"):
* Rule: the Forex Factory forecast against the previous value. Forecast higher than previous -> the
  currency stronger (for unemployment / jobless claims: lower is stronger). Equal, or no numbers (a
  speech): the rule has no call.
* Crowd: with ANTHROPIC_API_KEY in /etc/signal.env (and the `anthropic` package), Claude searches the
  web (news sites, bank previews, analysts, trader forums and posts) and counts which way most of them
  expect each pair to go, with the share of sources on that side. A few cents per news. NEWS_AI=0: off.
* Combined per pair (combine()): rule and crowd agree -> that way. No rule call -> the crowd. They
  disagree -> the crowd only when at least CROWD_WINS % of the sources agree, else the rule.
  Without the key (or if the search fails) the rule alone decides.

The call is worked out from PREP_FROM before the news and kept in data/news_view.json, so a restart
does not ask again.
"""
import json
import os
import re
import threading
import time
from pathlib import Path

FILE = Path(__file__).parent / "data" / "news_view.json"
BD_OFFSET = 6 * 3600
POST_BEFORE = 5 * 60        # user: post 5 minutes before the news
PREP_FROM = 30 * 60         # start working on the call this long before the news
AI_WAIT = 4 * 60            # the post waits for the AI until this long before the news, then uses the rule
MODEL = os.environ.get("NEWS_AI_MODEL", "claude-opus-5-5")
AI_ON = os.environ.get("NEWS_AI", "1") != "0" and bool(os.environ.get("ANTHROPIC_API_KEY"))
MAX_PAIRS = 3
CROWD_WINS = int(os.environ.get("NEWS_CROWD_WINS", "65"))   # % of sources the crowd needs to overrule the forecast rule
NEWS_PAIRS = ["EURUSD", "USDJPY", "GBPUSD"]   # user (2026-12-23): these three for every news, nothing else

PAIRS = []                  # the site's pairs (set by server.py)
MAIN = {                    # (not used for picking any more: NEWS_PAIRS) main pairs of each currency
    "USD": ["EURUSD", "USDJPY", "GBPUSD"],   # user: only these three for USD news
    "EUR": ["EURUSD", "EURJPY", "EURGBP", "EURAUD"],
    "GBP": ["GBPUSD", "GBPJPY", "EURGBP", "GBPAUD"],
    "JPY": ["USDJPY", "EURJPY", "GBPJPY", "AUDJPY"],
    "CAD": ["USDCAD", "CADJPY", "EURCAD", "AUDCAD"],
    "AUD": ["AUDUSD", "AUDJPY", "EURAUD", "AUDCAD"],
    "NZD": ["NZDUSD", "NZDJPY", "AUDNZD", "EURNZD"],
    "CHF": ["USDCHF", "EURCHF", "CHFJPY", "GBPCHF"],
}
LOWER_IS_GOOD = re.compile(r"unemployment|jobless|claims", re.I)

_lock = threading.Lock()
_views = {}                 # str(news time) -> {"pairs": [[pair, "up"|"down"], ...], "why", "by": "rule"|"crowd"|"rule+crowd", "how": [[pair, rule way, crowd way, crowd share %]], "ready", "shown", "results": [[pair, way, win|loss|draw|none]]}
_busy = set()
status = {"error": None, "ai": AI_ON}


# The first news signal (2026-12-23 19:30 BD) was made by hand before this code ran on the server;
# it is kept here so the site's history shows it and its result (user).
SEED = {"1798032600": {"pairs": [["EURUSD", "down"], ["USDJPY", "up"], ["GBPUSD", "down"]],
                       "why": "", "by": "manual", "ready": True, "shown": True,
                       # results: USD/JPY from the candles; EUR/USD and GBP/USD as the user saw them on the chart
                       # (Yahoo's prices that minute were wrong). AUD/USD was taken out (user: 3 pairs are enough)
                       "results": [["EURUSD", "down", "win"], ["USDJPY", "up", "win"], ["GBPUSD", "down", "win"]],
                       "news": ["USD Core PCE Price Index m/m", "USD Final GDP q/q", "CAD GDP m/m"]}}


def _load():
    try:
        _views.update(json.loads(FILE.read_text(encoding="utf-8")))
    except (FileNotFoundError, ValueError):
        pass
    for k, v in SEED.items():
        _views.setdefault(k, json.loads(json.dumps(v)))


HISTORY_DAYS = 400          # user (2026-12-23): a monthly history of the news signals, kept about a year


def _save():
    cut = time.time() - 3 * 86400
    keep = time.time() - HISTORY_DAYS * 86400      # posted signals stay for the monthly history (user)
    with _lock:
        for k in [k for k, v in _views.items() if int(k) < (keep if v.get("shown") else cut)]:
            del _views[k]
        data = json.dumps(_views, ensure_ascii=False)
    try:
        FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = FILE.with_suffix(".tmp")
        tmp.write_text(data, encoding="utf-8")
        tmp.replace(FILE)
    except OSError:
        pass


_load()


def _num(s):
    m = re.search(r"-?\d+(?:\.\d+)?", str(s or "").replace(",", ""))
    if not m:
        return None
    v = float(m.group())
    unit = str(s).strip()[-1:].upper()
    return v * {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}.get(unit, 1)


def _pairs_for(strength):
    """{"USD": 1, "CAD": -1} -> [["EURUSD", "down"], ["USDJPY", "up"], ...]: the main pairs of each
    currency that moved; a pair is left out when both its currencies point the same way."""
    out, seen = [], set()
    order = list(MAIN)
    for cur in sorted(strength, key=lambda c: (-abs(strength[c]), order.index(c) if c in order else 99)):
        for p in NEWS_PAIRS:
            if p in seen or (PAIRS and p not in PAIRS):
                continue
            v = strength.get(p[:3], 0) - strength.get(p[3:], 0)
            if v:
                seen.add(p)
                out.append([p, "up" if v > 0 else "down"])
    return out[:MAX_PAIRS]


def rule(items):
    """The call from the Forex Factory forecast against the previous value (no AI)."""
    strength = {}
    for n in items:
        f, p = _num(n.get("forecast")), _num(n.get("previous"))
        if f is None or p is None or f == p:
            continue
        up = (f > p) != bool(LOWER_IS_GOOD.search(n.get("title", "")))
        strength[n["cur"]] = strength.get(n["cur"], 0) + (1 if up else -1)
    strength = {c: (1 if v > 0 else -1) for c, v in strength.items() if v}
    pairs = _pairs_for(strength)
    if not pairs:
        return None
    strong = [c for c, v in strength.items() if v > 0]
    weak = [c for c, v in strength.items() if v < 0]
    text = " · ".join(([f"{'/'.join(strong)} শক্ত"] if strong else []) + ([f"{'/'.join(weak)} দুর্বল"] if weak else []))
    return {"pairs": pairs, "why": text, "by": "rule"}


PROMPT = """You are a forex news analyst for a Bangladeshi binary-options signal channel (1-minute trades).
High-impact news comes out at {when_utc} UTC ({when_bd} Bangladesh time):
{events}

Our own rule (forecast against previous value) says: {rule}

Search the web now, as widely as you can (news sites such as FXStreet, ForexLive, Reuters, Bloomberg,
Investing.com, DailyFX, bank previews, analysts, and what traders say on forums and social posts), for
what MOST people expect: the result against the forecast, and which way each pair moves in the first
minutes after the release. Count the sources: for each pair, the side most of them take, and the share
of the sources that take it (0-100). Report what the majority says, not your own view.

Give each of these pairs (up to {max_pairs}), and no other pair: {allowed}

Finish your answer with one line of JSON and nothing after it, exactly in this form:
{{"pairs": [{{"pair": "EURUSD", "dir": "down", "share": 70, "sources": 9}}, {{"pair": "USDJPY", "dir": "up", "share": 65, "sources": 8}}], "why": "<one short sentence in Bangla: what most sources expect and which currency gets stronger>"}}"""


def _ask_ai(nt, items, base=None):
    import anthropic   # only needed when the AI is on (pip install anthropic in the venv)

    client = anthropic.Anthropic()
    hm = lambda ts, off: time.strftime("%H:%M", time.gmtime(ts + off))   # noqa: E731
    events = "\n".join(f"- {n['cur']}: {n.get('title', '')} (forecast {n.get('forecast') or 'n/a'}, "
                       f"previous {n.get('previous') or 'n/a'})" for n in items)
    allowed = [p for p in NEWS_PAIRS if not PAIRS or p in PAIRS]   # the user's three pairs, for every news
    said = ", ".join(f"{p} {w}" for p, w in base["pairs"]) if base else "no call (forecast equals previous, or no numbers)"
    messages = [{"role": "user", "content": PROMPT.format(when_utc=hm(nt, 0), when_bd=hm(nt, BD_OFFSET), events=events,
                                                           rule=said, max_pairs=MAX_PAIRS, allowed=", ".join(allowed))}]
    resp = None
    for _ in range(4):   # a web-search turn can pause: send it back so it finishes
        resp = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "high"},
            tools=[{"type": "web_search_20260318", "name": "web_search", "max_uses": 12}],
            messages=messages,
        )
        if resp.stop_reason != "pause_turn":
            break
        messages = messages + [{"role": "assistant", "content": resp.content}]
    if resp.stop_reason == "refusal":
        raise RuntimeError("AI declined")
    text = "".join(b.text for b in resp.content if b.type == "text")
    return parse_ai(text, allowed)


def parse_ai(text, allowed):
    """The last JSON line of the AI's answer -> the crowd's view, checked against the pairs we trade:
    {"pairs": [[pair, way, share %], ...], "why", "by": "crowd"}."""
    found = re.findall(r"\{.*\}", text or "")
    if not found:
        raise ValueError("no JSON in the AI answer")
    data = json.loads(found[-1])
    pairs, seen = [], set()
    for x in data.get("pairs") or []:
        p = str(x.get("pair", "")).upper().replace("/", "")
        d = str(x.get("dir", "")).lower()
        try:
            share = max(0, min(100, int(float(x.get("share", 0)))))
        except (TypeError, ValueError):
            share = 0
        if p in allowed and p not in seen and d in ("up", "down"):
            seen.add(p)
            pairs.append([p, d, share])
    if not pairs:
        raise ValueError("no usable pair in the AI answer")
    return {"pairs": pairs[:MAX_PAIRS], "why": str(data.get("why") or "")[:200], "by": "crowd"}


def combine(base, crowd):
    """Forecast rule + the crowd from the web, pair by pair (user, 2026-12-24): agree -> that way; no rule
    call -> the crowd; disagree -> the crowd if at least CROWD_WINS % of its sources agree, else the rule."""
    if not crowd:
        return base
    ruled = dict((p, w) for p, w in (base or {}).get("pairs", []))
    pairs, how = [], []
    for p, way, share in crowd["pairs"]:
        r = ruled.get(p)
        if r is None or r == way or share >= CROWD_WINS:
            pairs.append([p, way])
        else:
            pairs.append([p, r])
        how.append([p, r, way, share])
    for p, w in ruled.items():                 # a pair only the rule gave
        if p not in {x[0] for x in pairs} and len(pairs) < MAX_PAIRS:
            pairs.append([p, w])
            how.append([p, w, None, 0])
    return {"pairs": pairs[:MAX_PAIRS], "why": crowd.get("why") or (base or {}).get("why", ""),
            "by": "rule+crowd" if base else "crowd", "how": how}


def _work(nt, items):
    key = str(nt)
    titles = [f"{n['cur']} {n.get('title', '')}" for n in items]
    base = rule(items)
    with _lock:
        if base and key not in _views:
            _views[key] = dict(base, ready=not AI_ON, news=titles)
    view = None
    if AI_ON:
        try:
            view = combine(base, _ask_ai(nt, items, base))
            status["error"] = None
        except Exception as exc:   # no package, network, odd answer: the rule's call stays
            status["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
            print(f"news_view: AI call failed for {key}: {status['error']}", flush=True)
    with _lock:
        if view:
            _views[key] = dict(view, ready=True, news=titles)
        elif key in _views:
            _views[key]["ready"] = True
        _busy.discard(key)
        v = _views.get(key)
    _save()
    print(f"news_view: {time.strftime('%H:%M', time.gmtime(nt + BD_OFFSET))} BD -> "
          f"{v['pairs'] if v else 'no call'} ({v['by'] if v else '-'})", flush=True)


def prepare(news, now):
    """Called on every tracker pass: starts working on the call for news coming within PREP_FROM
    (once per news; a call already on disk is not asked for again)."""
    groups = {}
    for n in news or []:
        groups.setdefault(n["t"], []).append(n)
    for nt, items in groups.items():
        key = str(nt)
        if not (nt - PREP_FROM <= now < nt - 60):
            continue
        with _lock:
            if key + ":tried" in _busy or (key in _views and _views[key].get("ready")):
                continue
            _busy.update((key, key + ":tried"))
        threading.Thread(target=_work, args=(nt, items), daemon=True).start()


def get(nt, now=None):
    """The call for the news at `nt` once it may be shown (POST_BEFORE before the news), else None.
    It waits for the AI until AI_WAIT before the news, then the rule's call is used."""
    now = time.time() if now is None else now
    if now < nt - POST_BEFORE:
        return None
    with _lock:
        v = _views.get(str(nt))
        if not v or (not v.get("ready") and now < nt - AI_WAIT):
            return None
        v["shown"] = True                  # shown on the site / channel: its result is worked out later
        return {"pairs": [list(p) for p in v["pairs"]], "why": v.get("why", ""), "by": v.get("by")}


# ---------- result of the news signal (user, 2026-12-23: show it in its own box) ----------
# The news minute's candle is the trade: entry = the close of the minute before (the price at the
# news time). No MTG for the news signal (user). win / loss / draw per pair.
RESULT_AFTER = 61           # the news candle has closed: worked out at once (user: fast), while the live closes are in memory
RESULT_GIVE_UP = 30 * 60    # no prices by then: no result
SESSION_END = 23 * 60 + 30  # user: the site's result box keeps today's news signals until the session closes (11:30 PM BD)


def _outcome(sources, nt, way):
    """win / loss / draw for one pair, or None while the prices cannot be compared yet: then the box
    says "রেজাল্ট আসছে…" (user, 2026-12-23). No MTG for the news signal (user). Entry = the close of the
    minute before the news (= the news candle's open, the price at HH:MM:00); WIN when the news candle
    closes on the signal's side of it. Both prices come from the same source (server.compare_closes)."""
    got = compare(sources, nt - 60, nt, way)
    return got[0] if got else None


compare = None              # set by server.py: server.compare_closes


def _resolve(key, closes_for, now):
    nt = int(key)
    with _lock:
        pairs = [list(p) for p in _views[key]["pairs"]]
    out = []
    for p, way in pairs:
        try:
            res = _outcome(closes_for(p), nt, way)
        except Exception:
            res = None
        out.append([p, way, res])
    done = all(r[2] for r in out) or now > nt + RESULT_GIVE_UP
    with _lock:
        if done:
            _views[key]["results"] = [[p, w, r or "none"] for p, w, r in out]
        _busy.discard(key + ":res")
    if done:
        _save()
        print(f"news_view: result {time.strftime('%H:%M', time.gmtime(nt + BD_OFFSET))} BD -> {out}", flush=True)
        if on_result:
            on_result(nt, _views[key])


on_result = None            # set by server.py: tells the channel (tg_notify.news_result)


def resolve_due(now, closes_for):
    """Called on every tracker pass: works out the result of a news signal once its candles closed."""
    with _lock:
        due = [k for k, v in _views.items() if v.get("shown") and v.get("results") is None
               and int(k) + RESULT_AFTER <= now and k + ":res" not in _busy]
        _busy.update(k + ":res" for k in due)
    for k in due:
        threading.Thread(target=_resolve, args=(k, closes_for, now), daemon=True).start()


def results(now):
    """Today's news signals (Bangladesh day), newest first, with their result once known, until the
    session closes at SESSION_END: [{"t", "news": [...], "pairs": [[pair, way, result or None]]}]."""
    bd = time.gmtime(now + BD_OFFSET)
    if bd.tm_hour * 60 + bd.tm_min >= SESSION_END:
        return []
    today = time.strftime("%Y-%m-%d", bd)
    out = []
    with _lock:
        for k, v in sorted(_views.items(), key=lambda kv: -int(kv[0])):
            if (v.get("shown") and int(k) <= now
                    and time.strftime("%Y-%m-%d", time.gmtime(int(k) + BD_OFFSET)) == today):
                res = v.get("results") or [[p, w, None] for p, w in v["pairs"]]
                out.append({"t": int(k), "news": list(v.get("news") or []), "pairs": [list(r) for r in res]})
    return out


def history(now):
    """Monthly history of the posted news signals whose result is known (user, 2026-12-23), newest
    month first: [{"month": "2026-12", "win", "loss", "draw", "items": [{"t", "news", "pairs"}]}]."""
    months = {}
    with _lock:
        for k, v in sorted(_views.items(), key=lambda kv: -int(kv[0])):
            if not (v.get("shown") and v.get("results") and int(k) <= now):
                continue
            key = time.strftime("%Y-%m", time.gmtime(int(k) + BD_OFFSET))
            m = months.setdefault(key, {"month": key, "win": 0, "loss": 0, "draw": 0, "items": []})
            for _p, _w, r in v["results"]:
                if r in ("win", "loss", "draw"):
                    m[r] += 1
            m["items"].append({"t": int(k), "news": list(v.get("news") or []),
                               "pairs": [list(r) for r in v["results"]]})
    return sorted(months.values(), key=lambda m: m["month"], reverse=True)[:12]
