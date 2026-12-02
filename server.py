"""
market-data-mcp — a remote MCP server for live, free market data, tuned for
flow-driven equity analysis: price action, volume, and options.

Transport is streamable-HTTP, so it works as a *remote* custom connector in
Cowork / claude.ai. The MCP endpoint is served at:  http://<host>:<port>/mcp

Design goals
------------
* FREE. Everything is sourced from Yahoo's keyless chart endpoint (price,
  volume, history, intraday) and the Yahoo options endpoint via yfinance.
  No API key, no brokerage account, read-only.
* RELIABLE. A managed HTTP session with retry/backoff and short-TTL caching
  (see providers.py). One bad ticker never fails a batch.
* TOKEN-CHEAP. The server computes the signals and returns small digests —
  put/call ratios, relative volume, the top unusual contracts — instead of
  dumping raw 300-row option chains into the model's context. Use the summary
  tools by default; reach for get_options_chain only when you need to eyeball
  specific strikes, and it still returns just a near-the-money window.

Tools
-----
get_quotes(symbols)                     latest price + change + volume per ticker
get_quote_history(symbol, range, ...)   parallel dates/closes for charting
get_price_action(symbol)                one-call snapshot: gap, VWAP, RVOL, 52w pos
get_volume_scan(symbols)                relative-volume / abnormal-volume ranking
get_options_summary(symbol, expiries)   put/call ratios, ATM IV, max pain, top flow
get_unusual_options(symbol, ...)        contracts trading big vs open interest
get_options_chain(symbol, expiry, ...)  bounded near-the-money chain window

Configuration (environment variables)
--------------------------------------
    PORT         Port to bind (default 8000). Hosts inject this.
    AUTH_TOKEN   If set, every request must send  Authorization: Bearer <token>.

Run:
    pip install -r requirements.txt
    python server.py            # -> http://localhost:8000/mcp
"""

import os

from mcp.server.fastmcp import FastMCP
from starlette.responses import JSONResponse, PlainTextResponse

import providers as P
import signals as S

AUTH_TOKEN = os.environ.get("AUTH_TOKEN", "").strip()
PORT = int(os.environ.get("PORT", "8000"))

mcp = FastMCP("market-data", host="0.0.0.0", port=PORT)


# --------------------------------------------------------------------------- #
# Quotes & history (kept backward-compatible with the original contract)
# --------------------------------------------------------------------------- #
@mcp.tool()
def get_quotes(symbols: str) -> dict:
    """Latest price for one or more US tickers, with change and volume.

    Args:
        symbols: Comma-separated tickers, case-insensitive, e.g. "AMD,MSFT,MU".

    Returns:
        JSON keyed by UPPERCASE ticker. Each value is either
        {"price","currency","asof","source","change","changePct","volume"} or
        {"error": "..."}. One bad ticker never fails the batch.
    """
    out: dict = {}
    for raw in symbols.split(","):
        sym = raw.strip().upper()
        if not sym:
            continue
        try:
            snap = P.quote_snapshot(sym)
            out[sym] = {
                "price": snap["price"],
                "currency": snap["currency"],
                "asof": snap["asof"],
                "source": "Yahoo Finance",
                "change": (
                    round(snap["price"] - snap["prevClose"], 4)
                    if snap["price"] is not None and snap["prevClose"] is not None
                    else None
                ),
                "changePct": S.change_pct(snap["price"], snap["prevClose"]),
                "volume": snap["volume"],
            }
        except Exception as exc:  # isolate per-ticker failures
            out[sym] = {"error": str(exc)}
    return out


@mcp.tool()
def get_quote_history(symbol: str, range: str = "1mo", interval: str = "1d") -> dict:
    """Historical closes for a ticker, as parallel arrays for charting.

    Args:
        symbol: A single ticker, e.g. "AMD".
        range: Look-back: 1d, 5d, 1mo, 3mo, 6mo, 1y, 2y, 5y, max.
        interval: Bar size: 1m, 5m, 15m, 30m, 1h, 1d, 1wk, 1mo.

    Returns:
        {"symbol","dates":[...],"closes":[...]} aligned by index.
        On failure: the same keys plus "error".
    """
    try:
        return P.history(symbol, range, interval)
    except Exception as exc:
        return {"symbol": symbol.strip().upper(), "dates": [], "closes": [], "error": str(exc)}


# --------------------------------------------------------------------------- #
# Price action
# --------------------------------------------------------------------------- #
@mcp.tool()
def get_price_action(symbol: str) -> dict:
    """One-call price-action read for a single ticker.

    Bundles the things a flow-driven analyst checks first: last price and %
    change, the overnight gap, session VWAP and whether price is above/below it,
    relative volume (RVOL) vs the 30-day average, and where price sits in its
    52-week range. All from keyless endpoints.

    Returns a single compact object (or {"symbol","error"}).
    """
    try:
        snap = P.quote_snapshot(symbol)
        closes, vols, meta = P.intraday(symbol)
        _, dvol = P.daily_closes_volumes(symbol, "3mo")
        avg30 = round(sum(dvol[-30:]) / min(30, len(dvol))) if dvol else None

        session_vwap = S.vwap(closes, vols)
        day_open = next((c for c in closes if c is not None), None)
        price = snap["price"]
        return {
            "symbol": snap["symbol"],
            "name": snap["name"],
            "price": price,
            "changePct": S.change_pct(price, snap["prevClose"]),
            "gapPct": S.gap_pct(day_open, snap["prevClose"]),
            "dayHigh": snap["dayHigh"],
            "dayLow": snap["dayLow"],
            "vwap": session_vwap,
            "vsVWAP": (
                "above" if price is not None and session_vwap is not None and price >= session_vwap
                else "below" if price is not None and session_vwap is not None
                else None
            ),
            "volume": snap["volume"],
            "avgVolume30d": avg30,
            "rvol": S.rvol(snap["volume"], avg30),
            "pct52wRange": S.pct_position_52w(price, snap["fiftyTwoWeekLow"], snap["fiftyTwoWeekHigh"]),
            "fiftyTwoWeekLow": snap["fiftyTwoWeekLow"],
            "fiftyTwoWeekHigh": snap["fiftyTwoWeekHigh"],
            "marketState": snap["marketState"],
            "asof": snap["asof"],
            "source": "Yahoo Finance",
        }
    except Exception as exc:
        return {"symbol": symbol.strip().upper(), "error": str(exc)}


@mcp.tool()
def get_volume_scan(symbols: str) -> dict:
    """Rank a watchlist by abnormal volume (relative volume / RVOL).

    For each ticker: today's volume, the 30-day average, RVOL (today / average),
    % change and dollar volume. The result is sorted by RVOL descending, so the
    names trading on unusual volume float to the top — the first filter for
    "where is the flow today".

    Args:
        symbols: Comma-separated tickers, e.g. "AMD,NVDA,SMCI,MU".

    Returns:
        {"scanned": N, "ranked": [ {symbol, rvol, volume, avgVolume30d,
        changePct, dollarVolume}, ... ], "errors": {sym: msg}}.
    """
    ranked, errors = [], {}
    for raw in symbols.split(","):
        sym = raw.strip().upper()
        if not sym:
            continue
        try:
            snap = P.quote_snapshot(sym)
            _, dvol = P.daily_closes_volumes(sym, "3mo")
            avg30 = round(sum(dvol[-30:]) / min(30, len(dvol))) if dvol else None
            vol = snap["volume"]
            price = snap["price"]
            ranked.append({
                "symbol": sym,
                "rvol": S.rvol(vol, avg30),
                "volume": vol,
                "avgVolume30d": avg30,
                "changePct": S.change_pct(price, snap["prevClose"]),
                "dollarVolume": round(vol * price) if vol and price else None,
            })
        except Exception as exc:
            errors[sym] = str(exc)
    ranked.sort(key=lambda r: (r["rvol"] is not None, r["rvol"] or 0), reverse=True)
    return {"scanned": len(ranked), "ranked": ranked, "errors": errors}


# --------------------------------------------------------------------------- #
# Options
# --------------------------------------------------------------------------- #
def _front_expiries(symbol: str, n: int) -> list:
    exps = P.option_expiries(symbol)
    n = max(1, min(int(n), 6))
    return exps[:n]


@mcp.tool()
def get_options_summary(symbol: str, expiries: int = 1) -> dict:
    """Digest of options positioning for a ticker — not the raw chain.

    Aggregates the nearest `expiries` expiration(s) into a small object:
    put/call volume ratio, put/call open-interest ratio, total call/put volume,
    ATM implied vol, max-pain strike, and the 5 most unusual contracts
    (volume vs open interest) across those expiries. This is the token-cheap way
    to ask "what are options saying".

    Args:
        symbol: A single ticker, e.g. "AMD".
        expiries: How many near-dated expirations to fold in (1-6, default 1).

    Returns a compact dict (or {"symbol","error"}).
    """
    try:
        sym = symbol.strip().upper()
        underlying = P.quote_snapshot(sym)["price"]
        exps = _front_expiries(sym, expiries)
        calls, puts = [], []
        for e in exps:
            ch = P.option_chain(sym, e)
            calls += ch["calls"]
            puts += ch["puts"]

        unusual = (
            S.rank_unusual(calls, "call", top=5)
            + S.rank_unusual(puts, "put", top=5)
        )
        unusual.sort(key=lambda x: x["volOI"], reverse=True)

        return {
            "symbol": sym,
            "underlying": underlying,
            "expiries": exps,
            "callVolume": int(sum(float(c.get("volume") or 0) for c in calls)),
            "putVolume": int(sum(float(p.get("volume") or 0) for p in puts)),
            "putCallVolumeRatio": S.put_call_volume_ratio(calls, puts),
            "putCallOIRatio": S.put_call_oi_ratio(calls, puts),
            "atmIV": S.atm_iv(calls, puts, underlying),
            "maxPain": S.max_pain(calls, puts) if len(exps) == 1 else None,
            "topFlow": unusual[:5],
            "source": "Yahoo Finance (options)",
        }
    except Exception as exc:
        return {"symbol": symbol.strip().upper(), "error": str(exc)}


@mcp.tool()
def get_unusual_options(
    symbol: str,
    side: str = "both",
    top: int = 10,
    min_vol_oi: float = 1.0,
    expiries: int = 1,
    sort: str = "premium",
) -> dict:
    """Surface contracts trading on abnormally high volume vs open interest.

    Qualifying contracts clear both a liquidity floor and vol/OI >= `min_vol_oi`
    (>= 1 means at least as many contracts changed hands today as were open going
    in — fresh positioning). Each row carries an estimated premium
    (volume * last * 100) so dollar size is visible. Already ranked and trimmed,
    so it stays cheap in tokens.

    Args:
        symbol: A single ticker.
        side: "call", "put", or "both" (default).
        top: Max contracts to return (default 10).
        min_vol_oi: Minimum volume/OI to qualify (default 1.0).
        expiries: How many near-dated expirations to scan (1-6, default 1).
        sort: "premium" (dollar size, default) or "voloi" (freshness).

    Returns:
        {"symbol","underlying","expiriesScanned","sort","contracts":[...]} or error.
    """
    try:
        sym = symbol.strip().upper()
        underlying = P.quote_snapshot(sym)["price"]
        exps = _front_expiries(sym, expiries)
        calls, puts = [], []
        for e in exps:
            ch = P.option_chain(sym, e)
            calls += ch["calls"]
            puts += ch["puts"]

        side = side.strip().lower()
        sort = sort.strip().lower()
        rows = []
        if side in ("call", "both"):
            rows += S.rank_unusual(calls, "call", top=top, min_vol_oi=min_vol_oi, sort=sort)
        if side in ("put", "both"):
            rows += S.rank_unusual(puts, "put", top=top, min_vol_oi=min_vol_oi, sort=sort)
        key = "volOI" if sort == "voloi" else "premium"
        rows.sort(key=lambda x: (x[key], x["premium"]), reverse=True)

        return {
            "symbol": sym,
            "underlying": underlying,
            "expiriesScanned": exps,
            "sort": sort,
            "contracts": rows[:top],
            "source": "Yahoo Finance (options)",
        }
    except Exception as exc:
        return {"symbol": symbol.strip().upper(), "error": str(exc)}


@mcp.tool()
def get_options_chain(symbol: str, expiry: str = "", around: int = 8) -> dict:
    """A bounded near-the-money slice of the option chain for one expiry.

    Returns only the `around` strikes on each side of the underlying (both calls
    and puts), with the fields that matter (strike, bid/ask, last, volume, OI,
    IV, ITM). Deliberately *not* the full chain — that keeps the payload small.
    For positioning signals prefer get_options_summary / get_unusual_options.

    Args:
        symbol: A single ticker.
        expiry: Expiration date "YYYY-MM-DD". Empty = nearest expiry.
        around: Strikes to include on each side of spot (default 8).

    Returns:
        {"symbol","expiry","underlying","calls":[...],"puts":[...],
         "availableExpiries":[...]} or error.
    """
    try:
        sym = symbol.strip().upper()
        exps = P.option_expiries(sym)
        exp = expiry.strip() or exps[0]
        if exp not in exps:
            return {"symbol": sym, "error": f"expiry {exp} not available",
                    "availableExpiries": exps}
        underlying = P.quote_snapshot(sym)["price"]
        ch = P.option_chain(sym, exp)
        return {
            "symbol": sym,
            "expiry": exp,
            "underlying": underlying,
            "calls": S.near_the_money(ch["calls"], underlying, around),
            "puts": S.near_the_money(ch["puts"], underlying, around),
            "availableExpiries": exps,
            "source": "Yahoo Finance (options)",
        }
    except Exception as exc:
        return {"symbol": symbol.strip().upper(), "error": str(exc)}


# --------------------------------------------------------------------------- #
# ASGI app: optional bearer auth + health check, then run
# --------------------------------------------------------------------------- #
class _BearerAuth:
    """Raw ASGI middleware. Guards everything except /health when AUTH_TOKEN set."""

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}"

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") == "/health":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        auth = headers.get(b"authorization", b"").decode()
        if auth != self.expected:
            resp = JSONResponse({"error": "unauthorized"}, status_code=401)
            return await resp(scope, receive, send)
        return await self.app(scope, receive, send)


def build_app():
    """Build the Starlette ASGI app (MCP at /mcp, plus /health and optional auth)."""
    app = mcp.streamable_http_app()

    async def health(_request):
        return PlainTextResponse("ok")

    app.add_route("/health", health, methods=["GET"])

    if AUTH_TOKEN:
        app.add_middleware(_BearerAuth, token=AUTH_TOKEN)
    return app


if __name__ == "__main__":
    import uvicorn

    auth_note = "ON (bearer token required)" if AUTH_TOKEN else "OFF"
    print(f"market-data-mcp: auth={auth_note}")
    print(f"Serving MCP at http://0.0.0.0:{PORT}/mcp")
    uvicorn.run(build_app(), host="0.0.0.0", port=PORT)
