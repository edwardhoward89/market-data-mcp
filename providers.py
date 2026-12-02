"""
providers.py — the data layer. Talks to free market-data sources, hides the
flakiness, and hands back small, already-shaped Python structures.

Reliability lives here, not in the tools:
  * One long-lived httpx client with a browser User-Agent.
  * Retry-with-backoff on every HTTP call (transient 5xx / resets / timeouts).
  * An in-process TTL cache so repeated calls within a few seconds don't refetch
    (faster, and it shields us from Yahoo rate limits).
  * A single shared yfinance session for the options endpoint (which needs
    Yahoo's cookie+crumb handshake) so we pay that cost once.

Price action, quotes, volume and history all go through Yahoo's keyless
`v8/finance/chart` JSON endpoint, which we call directly (no scraping). Options
go through yfinance, which manages the cookie/crumb dance for us.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Optional

import httpx

_UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
}

_CHART_HOSTS = (
    "https://query1.finance.yahoo.com",
    "https://query2.finance.yahoo.com",
)
_TIMEOUT = 12.0
_RETRIES = 3

_client = httpx.Client(headers=_UA, timeout=_TIMEOUT, follow_redirects=True)


# --------------------------------------------------------------------------- #
# Tiny thread-safe TTL cache
# --------------------------------------------------------------------------- #
class _TTLCache:
    def __init__(self) -> None:
        self._d: dict = {}
        self._lock = threading.Lock()

    def get(self, key, ttl: float):
        now = time.time()
        with self._lock:
            hit = self._d.get(key)
            if hit is not None and (now - hit[0]) < ttl:
                return hit[1]
        return None

    def put(self, key, value) -> None:
        with self._lock:
            self._d[key] = (time.time(), value)


_cache = _TTLCache()


def _utc_iso(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(ts, timezone.utc) if ts else datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_json(path: str, params: dict, retries: int = _RETRIES) -> dict:
    """GET JSON with retry/backoff, failing over between the two Yahoo hosts.

    Transient failures (5xx, 429, timeouts, connection resets) are retried.
    A non-transient 4xx (e.g. 404 unknown symbol) fails fast with a clean
    message — no point burning three round-trips on a ticker that doesn't exist.
    """
    last_exc: Optional[Exception] = None
    for attempt in range(retries):
        host = _CHART_HOSTS[attempt % len(_CHART_HOSTS)]
        try:
            r = _client.get(host + path, params=params)
            if r.status_code == 404:
                raise ValueError("unknown symbol or no data")
            if 400 <= r.status_code < 500 and r.status_code != 429:
                raise ValueError(f"upstream rejected request (HTTP {r.status_code})")
            r.raise_for_status()
            return r.json()
        except ValueError:
            raise  # non-transient; don't retry
        except Exception as exc:  # noqa: BLE001 - transient; retry with backoff
            last_exc = exc
            time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"upstream request failed after {retries} tries: {last_exc}")


# --------------------------------------------------------------------------- #
# Chart endpoint: price / quote / volume / history / intraday
# --------------------------------------------------------------------------- #
def chart(symbol: str, rng: str = "1d", interval: str = "1d",
          prepost: bool = False, ttl: float = 8.0) -> dict:
    """Raw chart result (meta + timestamp + OHLCV arrays), cached briefly."""
    symbol = symbol.strip().upper()
    key = ("chart", symbol, rng, interval, prepost)
    cached = _cache.get(key, ttl)
    if cached is not None:
        return cached
    j = _get_json(
        f"/v8/finance/chart/{symbol}",
        {"range": rng, "interval": interval, "includePrePost": str(prepost).lower()},
    )
    results = (j.get("chart") or {}).get("result")
    if not results:
        err = (j.get("chart") or {}).get("error")
        raise ValueError(f"no data for {symbol}" + (f": {err}" if err else ""))
    out = results[0]
    _cache.put(key, out)
    return out


def quote_snapshot(symbol: str) -> dict:
    """Compact live snapshot from chart meta: price, change, day range, volume,
    52-week range. Keyless and fast."""
    res = chart(symbol, "1d", "1d")
    m = res.get("meta", {})
    price = m.get("regularMarketPrice")
    prev = m.get("chartPreviousClose")
    return {
        "symbol": m.get("symbol", symbol.upper()),
        "name": m.get("shortName") or m.get("longName"),
        "price": round(price, 4) if price is not None else None,
        "prevClose": round(prev, 4) if prev is not None else None,
        "dayHigh": m.get("regularMarketDayHigh"),
        "dayLow": m.get("regularMarketDayLow"),
        "volume": m.get("regularMarketVolume"),
        "fiftyTwoWeekHigh": m.get("fiftyTwoWeekHigh"),
        "fiftyTwoWeekLow": m.get("fiftyTwoWeekLow"),
        "currency": m.get("currency", "USD"),
        "marketState": _market_state(m),
        "asof": _utc_iso(m.get("regularMarketTime")),
    }


def _market_state(meta: dict) -> str:
    """Best-effort PRE / REGULAR / POST / CLOSED from the trading-period window."""
    tp = meta.get("currentTradingPeriod") or {}
    now = time.time()
    try:
        pre = tp.get("pre", {})
        reg = tp.get("regular", {})
        post = tp.get("post", {})
        if reg and reg["start"] <= now < reg["end"]:
            return "REGULAR"
        if pre and pre["start"] <= now < pre["end"]:
            return "PRE"
        if post and post["start"] <= now < post["end"]:
            return "POST"
        return "CLOSED"
    except Exception:
        return "UNKNOWN"


def daily_closes_volumes(symbol: str, rng: str = "3mo") -> tuple:
    """Parallel (closes, volumes) arrays of daily bars, used for RVOL / averages."""
    res = chart(symbol, rng, "1d", ttl=300)
    q = (res.get("indicators", {}).get("quote") or [{}])[0]
    closes = [c for c in (q.get("close") or []) if c is not None]
    volumes = [v for v in (q.get("volume") or []) if v is not None]
    return closes, volumes


def intraday(symbol: str):
    """Today's 1-minute bars (regular + extended hours): (closes, volumes, meta)."""
    res = chart(symbol, "1d", "1m", prepost=True, ttl=30)
    q = (res.get("indicators", {}).get("quote") or [{}])[0]
    closes = q.get("close") or []
    volumes = q.get("volume") or []
    return closes, volumes, res.get("meta", {})


def history(symbol: str, rng: str = "1mo", interval: str = "1d") -> dict:
    """Parallel dates/closes arrays for charting (keyless, cached)."""
    symbol = symbol.strip().upper()
    res = chart(symbol, rng, interval, ttl=60)
    ts = res.get("timestamp") or []
    q = (res.get("indicators", {}).get("quote") or [{}])[0]
    closes_raw = q.get("close") or []
    intra = interval.endswith(("m", "h"))
    dates, closes = [], []
    for t, c in zip(ts, closes_raw):
        if c is None:
            continue
        dt = datetime.fromtimestamp(t, timezone.utc)
        dates.append(dt.strftime("%Y-%m-%dT%H:%M:%SZ") if intra else dt.strftime("%Y-%m-%d"))
        closes.append(round(float(c), 4))
    return {"symbol": symbol, "dates": dates, "closes": closes}


# --------------------------------------------------------------------------- #
# Options via yfinance (shared session handles Yahoo cookie/crumb)
# --------------------------------------------------------------------------- #
_yf_lock = threading.Lock()
_OPT_COLS = (
    "strike", "lastPrice", "bid", "ask", "volume",
    "openInterest", "impliedVolatility", "inTheMoney",
)


def _import_yf():
    import yfinance as yf  # local import keeps module import cheap
    return yf


def _records(df, expiry: str) -> list:
    """DataFrame -> list of compact dicts, NaN scrubbed to None."""
    import math

    out = []
    cols = [c for c in _OPT_COLS if c in df.columns]
    for row in df[cols].itertuples(index=False):
        rec = {"expiry": expiry}
        for col, val in zip(cols, row):
            if isinstance(val, float) and math.isnan(val):
                val = None
            elif hasattr(val, "item"):
                val = val.item()
            rec[col] = val
        out.append(rec)
    return out


def option_expiries(symbol: str) -> list:
    """List of available expiry strings (YYYY-MM-DD), cached for an hour."""
    symbol = symbol.strip().upper()
    key = ("expiries", symbol)
    cached = _cache.get(key, 3600)
    if cached is not None:
        return cached
    yf = _import_yf()
    with _yf_lock:
        exps = list(yf.Ticker(symbol).options)
    if not exps:
        raise ValueError(f"no option expiries for {symbol} (unknown ticker or upstream issue)")
    _cache.put(key, exps)
    return exps


def option_chain(symbol: str, expiry: str) -> dict:
    """{'calls': [...], 'puts': [...]} of compact records for one expiry, cached."""
    symbol = symbol.strip().upper()
    key = ("optchain", symbol, expiry)
    cached = _cache.get(key, 25)
    if cached is not None:
        return cached
    yf = _import_yf()
    with _yf_lock:
        oc = yf.Ticker(symbol).option_chain(expiry)
    data = {"calls": _records(oc.calls, expiry), "puts": _records(oc.puts, expiry)}
    _cache.put(key, data)
    return data
