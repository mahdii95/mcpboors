"""TSE Technical: a small, dependency-free MCP server for Tehran Stock Exchange technical analysis.

Read-only. Only sends GET requests to cdn.tsetmc.com. Uses only the Python standard library, so nothing
needs to be installed besides Python itself. Speaks MCP (JSON-RPC 2.0) over stdio, one message per line.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

VERSION = "1.1.0"
API = "https://cdn.tsetmc.com/api"
ALLOWED_HOST = "cdn.tsetmc.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.8",
    "Referer": "https://main.tsetmc.com/",
    "Origin": "https://main.tsetmc.com",
}
TIMEOUT = 30
MIN_GAP = 0.3  # seconds between upstream requests
MAX_ROWS = 600  # most rows one tool call returns
BT = 1e10  # rial per billion toman

# --------------------------------------------------------------------------------------------- HTTP


class ToolError(Exception):
    """An error message meant for the model."""


_cache: dict[str, tuple[float, object]] = {}
_lock = threading.Lock()
_last = 0.0


def fetch(path: str, ttl: float = 60) -> dict:
    """GET an API path and return parsed JSON, with a small cache and request spacing."""
    global _last
    url = API + path
    if urllib.parse.urlsplit(url).hostname != ALLOWED_HOST:
        raise ToolError("Refusing to call an unexpected host.")
    now = time.monotonic()
    hit = _cache.get(url)
    if hit and now - hit[0] < ttl:
        return hit[1]  # type: ignore[return-value]
    with _lock:
        wait = _last + MIN_GAP - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        last_err = None
        for attempt in range(4):
            try:
                req = urllib.request.Request(url, headers=HEADERS)
                with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                    body = r.read()
                break
            except urllib.error.HTTPError as e:
                if e.code == 500 and attempt >= 1:
                    raise ToolError("TSETMC answered HTTP 500: usually an unknown instrument code or date.") from e
                if e.code == 403 and attempt >= 1:
                    raise ToolError("TSETMC blocked the request (HTTP 403). It serves Iranian connections only.") from e
                last_err = f"HTTP {e.code}"
            except Exception as e:  # network errors and timeouts
                last_err = type(e).__name__
            time.sleep(1.5 * (attempt + 1))  # 1.5, 3, 4.5 s: TSETMC often rejects heavy calls briefly
        else:
            raise ToolError(
                f"Could not reach TSETMC after 4 tries ({last_err}). Wait a minute and retry; if it persists, check "
                "the internet connection and that Iranian sites are not routed through a foreign VPN."
            )
        _last = time.monotonic()
    try:
        data = json.loads(body)
    except ValueError as e:
        raise ToolError("TSETMC returned a non-JSON answer.") from e
    if len(_cache) > 200:
        _cache.clear()
    _cache[url] = (time.monotonic(), data)
    return data


# ------------------------------------------------------------------------------------------ helpers

_FA = str.maketrans("يكىۀ٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "یکیه" + "0123456789" * 2)


def fa(s) -> str:
    return str(s or "").translate(_FA).strip()


def key(s) -> str:
    return "".join(c for c in fa(s).lower() if c not in " .‌-")


def d2s(d: int) -> str:
    d = int(d)
    return f"{d // 10000:04d}-{d // 100 % 100:02d}-{d % 100:02d}"


def d2date(d: int) -> dt.date:
    d = int(d)
    return dt.date(d // 10000, d // 100 % 100, d % 100)


def rnd(x, n=2):
    if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))):
        return None
    r = round(float(x), n)
    return int(r) if r == int(r) and abs(r) > 100 else r


def search(query: str) -> list[dict]:
    q = fa(query)
    if not q:
        raise ToolError("Empty symbol. Pass a ticker such as 'فولاد'.")
    return fetch(f"/Instrument/GetInstrumentSearch/{urllib.parse.quote(q, safe='')}", ttl=3600)["instrumentSearch"]


def resolve(symbol: str) -> tuple[str, str]:
    """Ticker, name or numeric insCode -> (insCode, ticker)."""
    s = fa(symbol)
    if s.isdigit() and len(s) >= 10:
        return s, s
    hits = search(s)
    k = key(s)
    for field in ("lVal18AFC", "lVal30"):
        exact = [h for h in hits if key(h.get(field)) == k]
        if exact:
            # Prefer an active instrument when an old, deleted one has the same name.
            exact.sort(key=lambda h: (h.get("lastDate") or 0), reverse=True)
            return str(exact[0]["insCode"]), fa(exact[0]["lVal18AFC"])
    if len(hits) == 1:
        return str(hits[0]["insCode"]), fa(hits[0]["lVal18AFC"])
    if not hits:
        raise ToolError(f"No instrument matches '{symbol}'. Try tse_search.")
    names = ", ".join(f"{fa(h['lVal18AFC'])} ({fa(h['lVal30'])})" for h in hits[:6])
    raise ToolError(f"'{symbol}' is ambiguous: {names}. Pass the exact ticker or its ins_code.")


# ----------------------------------------------------------------------------------- price history


def adjustments(ins: str) -> list[tuple[int, float]]:
    """(event date, factor) pairs from TSETMC's price-adjustment list (capital increases and dividends)."""
    rows = fetch(f"/ClosingPrice/GetPriceAdjustList/{ins}", ttl=3600).get("priceAdjust") or []
    out = []
    for r in rows:
        adj, raw = r.get("pClosing"), r.get("pClosingNotAdjusted")
        if adj and raw and adj != raw:
            out.append((int(r["dEven"]), float(adj) / float(raw)))
    return out


def daily_bars(ins: str, adjusted: bool = True, include_live: bool = True) -> tuple[list[dict], list[dict]]:
    """Every traded day, oldest first: dicts with d (yyyymmdd int), o, h, l, c, last, v, value, n, yday.

    Returns (bars, adjustment events applied).
    """
    rows = fetch(f"/ClosingPrice/GetClosingPriceDailyList/{ins}/9999", ttl=120)["closingPriceDaily"]
    bars = []
    for r in rows:
        if not r.get("zTotTran"):  # no trades that day (symbol halted): no real bar
            continue
        bars.append(
            {
                "d": int(r["dEven"]),
                "o": float(r["priceFirst"]),
                "h": float(r["priceMax"]),
                "l": float(r["priceMin"]),
                "c": float(r["pClosing"]),
                "last": float(r["pDrCotVal"]),
                "v": float(r["qTotTran5J"]),
                "value": float(r["qTotCap"]),
                "n": int(r["zTotTran"]),
                "yday": float(r["priceYesterday"]),
            }
        )
    bars.sort(key=lambda b: b["d"])

    if include_live:
        try:
            cp = fetch(f"/ClosingPrice/GetClosingPriceInfo/{ins}", ttl=15)["closingPriceInfo"]
            d = int(cp.get("dEven") or 0)
            if d and (not bars or d > bars[-1]["d"]) and cp.get("zTotTran"):
                bars.append(
                    {
                        "d": d,
                        "o": float(cp["priceFirst"]),
                        "h": float(cp["priceMax"]),
                        "l": float(cp["priceMin"]),
                        "c": float(cp["pClosing"]),
                        "last": float(cp["pDrCotVal"]),
                        "v": float(cp["qTotTran5J"]),
                        "value": float(cp["qTotCap"]),
                        "n": int(cp["zTotTran"]),
                        "yday": float(cp["priceYesterday"]),
                        "live": True,
                    }
                )
        except ToolError:
            pass

    applied = []
    if adjusted and bars:
        events = gap_events(bars)
        if events:
            # Primary method: TSETMC sets each session's 'yesterday' price to the adjusted base after a capital
            # increase or dividend, so a 'yesterday' below the previous raw close marks an event. This catches
            # events missing from TSETMC's own adjustment list.
            listed = {d for d, _ in adjustments(ins)}
            for i, factor in reversed(events):
                for b in bars[:i]:
                    for f in ("o", "h", "l", "c", "last", "yday"):
                        b[f] *= factor
                    b["v"] /= factor
            return bars, [
                {"date": d2s(bars[i]["d"]), "factor": round(f, 4),
                 **({} if any(abs((d2date(bars[i]["d"]) - d2date(x)).days) <= 30 for x in listed)
                    else {"note": "not in TSETMC's adjustment list"})}
                for i, f in reversed(events)
            ]
        by_date = {b["d"]: i for i, b in enumerate(bars)}
        for ev_date, factor in adjustments(ins):
            # The event date is the last session before the adjustment when its close matches the
            # unadjusted price; otherwise the adjustment starts on that date. Detect which.
            i = by_date.get(ev_date)
            inclusive = i is not None and _is_pre_event(bars, i, factor)
            for b in bars:
                if b["d"] < ev_date or (inclusive and b["d"] == ev_date):
                    for f in ("o", "h", "l", "c", "last", "yday"):
                        b[f] *= factor
                    b["v"] /= factor  # keep value traded constant
            applied.append({"date": d2s(ev_date), "factor": round(factor, 4)})
    return bars, applied


def gap_events(bars: list[dict]) -> list[tuple[int, float]]:
    """(index of first post-event bar, factor) where 'yesterday' is clearly below the previous raw close."""
    out = []
    for i in range(1, len(bars)):
        prev, yday = bars[i - 1]["c"], bars[i]["yday"]
        if prev > 0 and yday > 0:
            f = yday / prev
            if 0.15 < f < 0.997:
                out.append((i, f))
    return out


def _is_pre_event(bars: list[dict], i: int, factor: float) -> bool:
    """True when bars[i] is the last session before the event: the next session's 'yesterday' price is the
    adjusted base (close * factor), not the raw close."""
    if i + 1 >= len(bars):
        return True
    nxt = bars[i + 1]["yday"]
    raw = bars[i]["c"]
    return abs(nxt - raw * factor) < abs(nxt - raw)


def aggregate(bars: list[dict], timeframe: str) -> list[dict]:
    if timeframe == "daily":
        return bars
    groups: dict[object, list[dict]] = {}
    for b in bars:
        day = d2date(b["d"])
        if timeframe == "weekly":
            g = day - dt.timedelta(days=(day.weekday() - 5) % 7)  # Iranian week starts on Saturday
        else:
            g = (day.year, day.month)
        groups.setdefault(g, []).append(b)
    out = []
    for g in sorted(groups):
        grp = groups[g]
        out.append(
            {
                "d": grp[-1]["d"],
                "o": grp[0]["o"],
                "h": max(x["h"] for x in grp),
                "l": min(x["l"] for x in grp),
                "c": grp[-1]["c"],
                "last": grp[-1]["last"],
                "v": sum(x["v"] for x in grp),
                "value": sum(x["value"] for x in grp),
                "n": sum(x["n"] for x in grp),
                "yday": grp[0]["yday"],
                **({"live": True} if grp[-1].get("live") else {}),
            }
        )
    return out


# ------------------------------------------------------------------------------------------ indicators


def sma(xs: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(xs)
    s = 0.0
    for i, x in enumerate(xs):
        s += x
        if i >= n:
            s -= xs[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(xs: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(xs)
    if len(xs) < n:
        return out
    k = 2 / (n + 1)
    e = sum(xs[:n]) / n
    out[n - 1] = e
    for i in range(n, len(xs)):
        e = xs[i] * k + e * (1 - k)
        out[i] = e
    return out


def rsi(xs: list[float], n: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(xs)
    if len(xs) <= n:
        return out
    gains = [max(xs[i] - xs[i - 1], 0) for i in range(1, len(xs))]
    losses = [max(xs[i - 1] - xs[i], 0) for i in range(1, len(xs))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for i in range(n, len(xs)):
        if i > n:
            ag = (ag * (n - 1) + gains[i - 1]) / n
            al = (al * (n - 1) + losses[i - 1]) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def atr(bars: list[dict], n: int = 14) -> list[float | None]:
    tr = []
    for i, b in enumerate(bars):
        pc = bars[i - 1]["c"] if i else b["c"]
        tr.append(max(b["h"] - b["l"], abs(b["h"] - pc), abs(b["l"] - pc)))
    out: list[float | None] = [None] * len(bars)
    if len(tr) < n:
        return out
    a = sum(tr[:n]) / n
    out[n - 1] = a
    for i in range(n, len(tr)):
        a = (a * (n - 1) + tr[i]) / n
        out[i] = a
    return out


def macd(xs: list[float]) -> tuple[list, list, list]:
    e12, e26 = ema(xs, 12), ema(xs, 26)
    line = [a - b if a is not None and b is not None else None for a, b in zip(e12, e26)]
    vals = [x for x in line if x is not None]
    sig_part = ema(vals, 9)
    sig: list[float | None] = [None] * (len(line) - len(vals)) + sig_part
    hist = [a - b if a is not None and b is not None else None for a, b in zip(line, sig)]
    return line, sig, hist


def bollinger(xs: list[float], n: int = 20, k: float = 2) -> tuple[list, list, list]:
    mid = sma(xs, n)
    up: list[float | None] = [None] * len(xs)
    lo: list[float | None] = [None] * len(xs)
    for i in range(n - 1, len(xs)):
        w = xs[i - n + 1 : i + 1]
        m = mid[i]
        sd = math.sqrt(sum((x - m) ** 2 for x in w) / n)
        up[i], lo[i] = m + k * sd, m - k * sd
    return mid, up, lo


def stoch(bars: list[dict], n: int = 14, d: int = 3) -> tuple[list, list]:
    k: list[float | None] = [None] * len(bars)
    for i in range(n - 1, len(bars)):
        w = bars[i - n + 1 : i + 1]
        hh, ll = max(b["h"] for b in w), min(b["l"] for b in w)
        k[i] = 50.0 if hh == ll else (bars[i]["c"] - ll) / (hh - ll) * 100
    vals = [x for x in k if x is not None]
    dline = [None] * (len(k) - len(vals)) + sma(vals, d)
    return k, dline


def obv(bars: list[dict]) -> list[float]:
    out, s = [], 0.0
    for i, b in enumerate(bars):
        if i:
            s += b["v"] if b["c"] > bars[i - 1]["c"] else -b["v"] if b["c"] < bars[i - 1]["c"] else 0
        out.append(s)
    return out


def levels(bars: list[dict], window: int = 5, tolerance: float = 0.02) -> list[dict]:
    """Support/resistance zones from swing highs and lows, clustered within `tolerance`."""
    piv = []
    for i in range(window, len(bars) - window):
        seg = bars[i - window : i + window + 1]
        if bars[i]["h"] == max(b["h"] for b in seg):
            piv.append((bars[i]["h"], bars[i]["d"]))
        if bars[i]["l"] == min(b["l"] for b in seg):
            piv.append((bars[i]["l"], bars[i]["d"]))
    piv.sort()
    zones: list[dict] = []
    for p, d in piv:
        if zones and p <= zones[-1]["hi"] * (1 + tolerance):
            z = zones[-1]
            z["hi"] = max(z["hi"], p)
            z["prices"].append(p)
            z["last"] = max(z["last"], d)
        else:
            zones.append({"lo": p, "hi": p, "prices": [p], "last": d})
    return [
        {
            "price": rnd(sum(z["prices"]) / len(z["prices"]), 0),
            "zone": [rnd(z["lo"], 0), rnd(z["hi"], 0)],
            "touches": len(z["prices"]),
            "last_touch": d2s(z["last"]),
        }
        for z in zones
    ]


# ------------------------------------------------------------------------------------------------ tools

TOOLS: dict[str, dict] = {}


def tool(name: str, description: str, properties: dict, required: list[str] | None = None):
    def reg(fn):
        TOOLS[name] = {
            "fn": fn,
            "spec": {
                "name": name,
                "description": description,
                "inputSchema": {"type": "object", "properties": properties, "required": required or []},
                "annotations": {"readOnlyHint": True, "openWorldHint": True},
            },
        }
        return fn

    return reg


SYMBOL = {"type": "string", "description": "Ticker, exact company name or ins_code, e.g. 'فولاد'."}
TIMEFRAME = {"type": "string", "enum": ["daily", "weekly", "monthly"], "default": "daily",
             "description": "Bar size. Weeks start on Saturday."}


@tool("tse_search", "Find Tehran Stock Exchange / Fara Bourse instruments by ticker or name.",
      {"query": {"type": "string", "description": "Ticker or name, e.g. 'فولاد'."}}, ["query"])
def t_search(query: str):
    hits = search(query)
    return {
        "matches": [
            {"symbol": fa(h["lVal18AFC"]), "name": fa(h["lVal30"]), "ins_code": str(h["insCode"]),
             "market": fa(h.get("flowTitle")), "last_trade_date": d2s(h["lastDate"]) if h.get("lastDate") else None}
            for h in hits[:15]
        ]
    }


@tool(
    "tse_history",
    "Full OHLCV price history of one instrument, oldest first, ADJUSTED for capital increases and dividends by "
    "default, so charts have no false gaps. Includes today's live bar while the market is open (marked live). "
    "Rows: [date, open, high, low, close, volume, value_billion_toman, trades]. close is the official closing "
    "price (pClosing). Prices in Rial.",
    {
        "symbol": SYMBOL,
        "timeframe": TIMEFRAME,
        "bars": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS, "default": 120, "description": "Latest N bars."},
        "start": {"type": "string", "description": "Optional first date YYYY-MM-DD (overrides bars, still capped)."},
        "adjusted": {"type": "boolean", "default": True},
    },
    ["symbol"],
)
def t_history(symbol: str, timeframe: str = "daily", bars: int = 120, start: str | None = None, adjusted: bool = True):
    ins, ticker = resolve(symbol)
    data, applied = daily_bars(ins, adjusted)
    total_days = len(data)
    agg = aggregate(data, timeframe)
    if start:
        s = int(start.replace("-", ""))
        agg = [b for b in agg if b["d"] >= s][:MAX_ROWS]
        note = f"from {start}" + (" (capped)" if len(agg) == MAX_ROWS else "")
    else:
        agg = agg[-min(bars, MAX_ROWS):]
        note = f"latest {len(agg)} bars"
    return {
        "symbol": ticker,
        "ins_code": ins,
        "timeframe": timeframe,
        "adjusted": adjusted,
        "history_starts": d2s(data[0]["d"]) if data else None,
        "traded_days_available": total_days,
        "adjustments_applied": applied[:30] if adjusted else [],
        "selection": note,
        "live_bar": bool(agg and agg[-1].get("live")),
        "columns": ["date", "open", "high", "low", "close", "volume", "value_bt", "trades"],
        "rows": [[d2s(b["d"]), rnd(b["o"], 0), rnd(b["h"], 0), rnd(b["l"], 0), rnd(b["c"], 0), int(b["v"]),
                  rnd(b["value"] / BT, 2), b["n"]] for b in agg],
    }


@tool(
    "tse_indicators",
    "Technical snapshot of one instrument computed on ADJUSTED prices: SMA/EMA 20-50-100-200, RSI(14), MACD(12,26,9), "
    "Bollinger(20,2), Stochastic(14,3), ATR(14), OBV trend, volume vs 20-bar average, 52-week range, support and "
    "resistance zones from swing points, plus the last `recent` values of the main indicators.",
    {"symbol": SYMBOL, "timeframe": TIMEFRAME,
     "recent": {"type": "integer", "minimum": 1, "maximum": 60, "default": 10},
     "levels_lookback": {"type": "integer", "minimum": 30, "maximum": 1000, "default": 250,
                         "description": "Bars used to find support/resistance."}},
    ["symbol"],
)
def t_indicators(symbol: str, timeframe: str = "daily", recent: int = 10, levels_lookback: int = 250):
    ins, ticker = resolve(symbol)
    data, _ = daily_bars(ins, True)
    bars = aggregate(data, timeframe)
    if len(bars) < 30:
        raise ToolError(f"Only {len(bars)} bars available; too few for indicators.")
    c = [b["c"] for b in bars]
    v = [b["v"] for b in bars]
    i = len(bars) - 1
    s = {n: sma(c, n) for n in (20, 50, 100, 200)}
    e = {n: ema(c, n) for n in (20, 50, 100, 200)}
    r = rsi(c)
    ml, ms, mh = macd(c)
    bm, bu, bl = bollinger(c)
    sk, sd = stoch(bars)
    a = atr(bars)
    ob = obv(bars)
    vavg = sma(v, 20)
    price = c[i]

    year = [b for b in data if d2date(b["d"]) >= d2date(data[-1]["d"]) - dt.timedelta(days=365)]
    hi52, lo52 = max(b["h"] for b in year), min(b["l"] for b in year)
    zones = levels(bars[-levels_lookback:])
    supports = sorted([z for z in zones if z["price"] < price], key=lambda z: -z["price"])[:4]
    resist = sorted([z for z in zones if z["price"] > price], key=lambda z: z["price"])[:4]

    def pct(x):
        return rnd((price / x - 1) * 100, 2) if x else None

    def tail(xs, n):
        return [rnd(x, n) for x in xs[-recent:]]

    return {
        "symbol": ticker,
        "timeframe": timeframe,
        "date": d2s(bars[i]["d"]),
        "live_bar": bool(bars[i].get("live")),
        "price": rnd(price, 0),
        "change_pct": rnd((price / c[i - 1] - 1) * 100, 2) if i else None,
        "moving_averages": {
            f"{kind}{n}": {"value": rnd(arr[i], 0), "price_vs_pct": pct(arr[i])}
            for kind, src in (("sma", s), ("ema", e)) for n, arr in src.items() if arr[i] is not None
        },
        "rsi14": rnd(r[i], 1),
        "macd": {"line": rnd(ml[i], 1), "signal": rnd(ms[i], 1), "hist": rnd(mh[i], 1),
                 "hist_prev": rnd(mh[i - 1], 1)},
        "bollinger": {"mid": rnd(bm[i], 0), "upper": rnd(bu[i], 0), "lower": rnd(bl[i], 0),
                      "width_pct": rnd((bu[i] - bl[i]) / bm[i] * 100, 2) if bm[i] else None,
                      "pct_b": rnd((price - bl[i]) / (bu[i] - bl[i]), 2) if bu[i] and bu[i] != bl[i] else None},
        "stochastic": {"k": rnd(sk[i], 1), "d": rnd(sd[i], 1)},
        "atr14": {"value": rnd(a[i], 0), "pct_of_price": rnd(a[i] / price * 100, 2) if a[i] else None},
        "volume": {"last": int(v[i]), "avg20": int(vavg[i]) if vavg[i] else None,
                   "ratio": rnd(v[i] / vavg[i], 2) if vavg[i] else None},
        "obv_change_20": rnd(ob[i] - ob[i - 20], 0) if i >= 20 else None,
        "range_52w": {"high": rnd(hi52, 0), "low": rnd(lo52, 0), "from_high_pct": pct(hi52), "from_low_pct": pct(lo52)},
        "supports": supports,
        "resistances": resist,
        "recent": {
            "dates": [d2s(b["d"]) for b in bars[-recent:]],
            "close": tail(c, 0),
            "rsi14": tail(r, 1),
            "macd_hist": tail(mh, 1),
            "volume_ratio": [rnd(x / y, 2) if y else None for x, y in zip(v[-recent:], vavg[-recent:])],
        },
    }


@tool(
    "tse_real_legal",
    "Daily real (individual, حقیقی) vs legal (institutional, حقوقی) money flow of one instrument, oldest first, "
    "for up to 600 trading days, plus sums over the last 5/20/60 days. Values in billion toman. per-capita = "
    "average trade size per real buyer/seller; buyer_power = per-capita buy / per-capita sell (قدرت خریدار).",
    {"symbol": SYMBOL, "days": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS, "default": 60}},
    ["symbol"],
)
def t_real_legal(symbol: str, days: int = 60):
    ins, ticker = resolve(symbol)
    rows = fetch(f"/ClientType/GetClientTypeHistory/{ins}", ttl=300).get("clientType") or []
    rows = sorted(rows, key=lambda r: int(r["recDate"]))
    out = []
    for r in rows:
        bic, sic = r.get("buy_I_Count") or 0, r.get("sell_I_Count") or 0
        pcb = r["buy_I_Value"] / bic / BT if bic else None
        pcs = r["sell_I_Value"] / sic / BT if sic else None
        out.append({
            "d": int(r["recDate"]),
            "net_real": (r["buy_I_Value"] - r["sell_I_Value"]) / BT,
            "real_buy": r["buy_I_Value"] / BT,
            "real_sell": r["sell_I_Value"] / BT,
            "real_buyers": int(bic),
            "real_sellers": int(sic),
            "pc_buy": pcb,
            "pc_sell": pcs,
            "power": pcb / pcs if pcb and pcs else None,
            "real_share_buy_pct": r["buy_I_Volume"] / (r["buy_I_Volume"] + r["buy_N_Volume"]) * 100
            if (r["buy_I_Volume"] + r["buy_N_Volume"]) else None,
        })

    def window(n):
        w = out[-n:]
        if not w:
            return None
        return {"days": len(w), "net_real_bt": rnd(sum(x["net_real"] for x in w), 2),
                "days_net_inflow": sum(1 for x in w if x["net_real"] > 0)}

    sel = out[-min(days, MAX_ROWS):]
    return {
        "symbol": ticker,
        "history_starts": d2s(out[0]["d"]) if out else None,
        "unit": "billion toman (per-capita in billion toman per person)",
        "sums": {"last5": window(5), "last20": window(20), "last60": window(60)},
        "columns": ["date", "net_real", "real_buy", "real_sell", "real_buyers", "real_sellers", "pc_buy", "pc_sell",
                    "buyer_power", "real_share_of_buy_pct"],
        "rows": [[d2s(x["d"]), rnd(x["net_real"], 2), rnd(x["real_buy"], 2), rnd(x["real_sell"], 2), x["real_buyers"],
                  x["real_sellers"], rnd(x["pc_buy"], 3), rnd(x["pc_sell"], 3), rnd(x["power"], 2),
                  rnd(x["real_share_buy_pct"], 1)] for x in sel],
    }


def index_list() -> list[dict]:
    return fetch("/Index/GetIndexB1LastAll/All/1", ttl=600)["indexB1"]


@tool(
    "tse_index_history",
    "Long daily/weekly/monthly history of a TSE index (total, equal-weight or any sector), oldest first. "
    "Pass part of the Persian index name (e.g. 'شاخص كل', 'هم وزن', 'خودرو') or its ins_code. Without a name, "
    "lists available indices.",
    {"index": {"type": "string", "description": "Index name fragment or ins_code. Omit to list indices."},
     "timeframe": TIMEFRAME,
     "bars": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS, "default": 250}},
)
def t_index(index: str | None = None, timeframe: str = "daily", bars: int = 250):
    idx = index_list()
    if not index:
        return {"indices": [{"name": fa(x["lVal30"]), "ins_code": str(x["insCode"])} for x in idx]}
    s = fa(index)
    if s.isdigit() and len(s) >= 10:
        code, name = s, s
    else:
        k = key(s)
        hits = [x for x in idx if key(x["lVal30"]) == k] or [x for x in idx if k in key(x["lVal30"])]
        if len(hits) != 1:
            names = ", ".join(fa(x["lVal30"]) for x in (hits or idx)[:10])
            raise ToolError(f"Index '{index}' is ambiguous or unknown. Candidates: {names}")
        code, name = str(hits[0]["insCode"]), fa(hits[0]["lVal30"])
    rows = fetch(f"/Index/GetIndexB2History/{code}", ttl=300)["indexB2"]
    data = []
    for r in sorted(rows, key=lambda r: int(r["dEven"])):
        c = float(r["xNivInuClMresIbs"])
        h, l = float(r["xNivInuPhMresIbs"]), float(r["xNivInuPbMresIbs"])
        if not (l <= c <= h and h <= l * 1.25):  # the API stores some highs/lows at a different scale
            h = l = c
        data.append({"d": int(r["dEven"]), "o": c, "h": h, "l": l, "c": c, "last": c, "v": 0, "value": 0, "n": 0,
                     "yday": c})
    agg = aggregate(data, timeframe)[-min(bars, MAX_ROWS):]
    return {
        "index": name,
        "ins_code": code,
        "timeframe": timeframe,
        "history_starts": d2s(data[0]["d"]) if data else None,
        "note": "high/low equal close where TSETMC's stored high/low were unusable",
        "columns": ["date", "high", "low", "close", "change_pct"],
        "rows": [[d2s(b["d"]), rnd(b["h"], 1), rnd(b["l"], 1), rnd(b["c"], 1),
                  rnd((b["c"] / agg[j - 1]["c"] - 1) * 100, 2) if j else None] for j, b in enumerate(agg)],
    }


@tool(
    "tse_intraday",
    "Intraday candles of one instrument for one session, built from every individual trade (cancelled trades "
    "excluded). Today while the market is open, or any past trading day. Prices are NOT adjusted.",
    {"symbol": SYMBOL,
     "date": {"type": "string", "description": "YYYY-MM-DD; omit for today."},
     "minutes": {"type": "integer", "enum": [1, 5, 15, 30, 60], "default": 15}},
    ["symbol"],
)
def t_intraday(symbol: str, date: str | None = None, minutes: int = 15):
    ins, ticker = resolve(symbol)
    if date:
        d = date.replace("-", "")
        trades = fetch(f"/Trade/GetTradeHistory/{ins}/{d}/false", ttl=3600).get("tradeHistory") or []
    else:
        trades = fetch(f"/Trade/GetTrade/{ins}", ttl=20).get("trade") or []
    trades = sorted((t for t in trades if not t.get("canceled")), key=lambda t: t["nTran"])
    if not trades:
        return {"symbol": ticker, "date": date or "today", "note": "No trades for that session.", "rows": []}
    buckets: dict[int, list[dict]] = {}
    for t in trades:
        h = int(t["hEven"])
        mins = (h // 10000) * 60 + (h // 100 % 100)
        buckets.setdefault(mins // minutes * minutes, []).append(t)
    rows = []
    for m in sorted(buckets):
        g = buckets[m]
        p = [x["pTran"] for x in g]
        vol = sum(x["qTitTran"] for x in g)
        rows.append([f"{m // 60:02d}:{m % 60:02d}", rnd(p[0], 0), rnd(max(p), 0), rnd(min(p), 0), rnd(p[-1], 0), int(vol),
                     rnd(sum(x["pTran"] * x["qTitTran"] for x in g) / vol, 0), len(g)])
    total_v = sum(x["qTitTran"] for x in trades)
    return {
        "symbol": ticker,
        "date": date or "today",
        "trades": len(trades),
        "vwap": rnd(sum(x["pTran"] * x["qTitTran"] for x in trades) / total_v, 0),
        "columns": ["time", "open", "high", "low", "close", "volume", "vwap", "trades"],
        "rows": rows[-MAX_ROWS:],
    }


# ---------------------------------------------------------------------------------------- MCP stdio

INSTRUCTIONS = (
    "Read-only Tehran Stock Exchange data for technical analysis, from TSETMC. Prices are in Rial (÷10 = Toman). "
    "tse_history and tse_indicators use prices adjusted for capital increases and dividends. Dates are Gregorian. "
    "The market trades Saturday to Wednesday mornings. Not financial advice."
)


_out_lock = threading.Lock()


def send(msg: dict) -> None:
    with _out_lock:
        sys.stdout.buffer.write(json.dumps(msg, ensure_ascii=False).encode("utf-8") + b"\n")
        sys.stdout.buffer.flush()


def handle(msg: dict) -> None:
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:  # notification
        return
    try:
        if method == "initialize":
            pv = (msg.get("params") or {}).get("protocolVersion") or "2025-06-18"
            result = {"protocolVersion": pv, "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "tse-technical", "version": VERSION}, "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [t["spec"] for t in TOOLS.values()]}
        elif method == "tools/call":
            p = msg.get("params") or {}
            t = TOOLS.get(p.get("name"))
            if not t:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"Unknown tool {p.get('name')}"}})
                return
            try:
                out = t["fn"](**(p.get("arguments") or {}))
                text = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
                result = {"content": [{"type": "text", "text": text}], "isError": False}
            except ToolError as e:
                result = {"content": [{"type": "text", "text": str(e)}], "isError": True}
            except TypeError as e:
                result = {"content": [{"type": "text", "text": f"Bad arguments: {e}"}], "isError": True}
            except Exception as e:
                traceback.print_exc(file=sys.stderr)
                result = {"content": [{"type": "text", "text": f"Internal error: {type(e).__name__}: {e}"}],
                          "isError": True}
        elif method in ("resources/list", "prompts/list"):
            result = {method.split("/")[0]: []}
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}})
            return
        send({"jsonrpc": "2.0", "id": mid, "result": result})
    except Exception as e:  # never let one bad message kill the server
        traceback.print_exc(file=sys.stderr)
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}})


def main() -> None:
    for raw in iter(sys.stdin.buffer.readline, b""):
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        # Run tool calls in threads so a slow request does not block pings or other calls.
        if msg.get("method") == "tools/call":
            threading.Thread(target=handle, args=(msg,), daemon=True).start()
        else:
            handle(msg)


if __name__ == "__main__":
    main()
