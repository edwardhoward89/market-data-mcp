"""
market-data-mcp — a small remote MCP server that serves live US stock quotes.

Transport is streamable-HTTP, so it works as a *remote* custom connector in
Cowork / claude.ai. The MCP endpoint is served at:  http://<host>:<port>/mcp

Tools
-----
get_quotes(symbols: str) -> dict
    symbols: comma-separated tickers, case-insensitive, e.g. "AMD,MSFT,MU".
    Returns JSON keyed by UPPERCASE ticker:
        {"AMD": {"price": 552.05, "currency": "USD",
                 "asof": "2026-07-06T20:00:00Z", "source": "Yahoo Finance"}, ...}
    A per-ticker failure yields {"TICKER": {"error": "..."}} and the rest
    still succeed.

get_quote_history(symbol, range="1mo", interval="1d") -> dict
    Parallel `dates` and `closes` arrays for charting.

Configuration (all via environment variables)
----------------------------------------------
    PORT           Port to bind (default 8000). Hosts like Render inject this.
    DATA_PROVIDER  "yahoo" (default, no key) | "finnhub" | "alphavantage".
    API_KEY        API key for finnhub / alphavantage.
    AUTH_TOKEN     If set, every request must send  Authorization: Bearer <token>.

Run:
    pip install -r requirements.txt
    python server.py            # -> http://localhost:8000/mcp
"""

import os
from datetime import datetime, timezone

import httpx
import yfinance as yf
from mcp.server.fastmcp import FastMCP
from starlette.responses import JSONResponse, PlainTextResponse

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
PROVIDER = os.environ.get("DATA_PROVIDER", "yahoo").strip().lower()
API_KEY = os.environ.get("API_KEY", "").strip()
AUTH_TOKEN = os.environ.get("AUTH_TOKEN", "").strip()
PORT = int(os.environ.get("PORT", "8000"))

mcp = FastMCP("market-data", host="0.0.0.0", port=PORT)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# Provider adapters for live quotes
# Each returns {"price","currency","asof","source"} or raises on failure.
# --------------------------------------------------------------------------- #
def _yahoo_quote(symbol: str) -> dict:
    fi = yf.Ticker(symbol).fast_info
    price = fi.last_price
    if price is None:
        raise ValueError("no price returned")
    try:
        currency = fi.currency or "USD"
    except Exception:
        currency = "USD"
    return {
        "price": round(float(price), 4),
        "currency": currency,
        "asof": _utcnow_iso(),
        "source": "Yahoo Finance",
    }


def _finnhub_quote(symbol: str) -> dict:
    if not API_KEY:
        raise ValueError("API_KEY env var is required for DATA_PROVIDER=finnhub")
    r = httpx.get(
        "https://finnhub.io/api/v1/quote",
        params={"symbol": symbol, "token": API_KEY},
        timeout=10,
    )
    r.raise_for_status()
    d = r.json()
    price = d.get("c")
    if not price:
        raise ValueError("no price returned (unknown symbol or rate limit)")
    ts = d.get("t")
    asof = (
        datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if ts
        else _utcnow_iso()
    )
    return {"price": round(float(price), 4), "currency": "USD", "asof": asof, "source": "Finnhub"}


def _alphavantage_quote(symbol: str) -> dict:
    if not API_KEY:
        raise ValueError("API_KEY env var is required for DATA_PROVIDER=alphavantage")
    r = httpx.get(
        "https://www.alphavantage.co/query",
        params={"function": "GLOBAL_QUOTE", "symbol": symbol, "apikey": API_KEY},
        timeout=10,
    )
    r.raise_for_status()
    q = r.json().get("Global Quote", {})
    price = q.get("05. price")
    if not price:
        raise ValueError("no price returned (unknown symbol or rate limit)")
    day = q.get("07. latest trading day")
    asof = f"{day}T20:00:00Z" if day else _utcnow_iso()
    return {
        "price": round(float(price), 4),
        "currency": "USD",
        "asof": asof,
        "source": "Alpha Vantage",
    }


_QUOTE_PROVIDERS = {
    "yahoo": _yahoo_quote,
    "finnhub": _finnhub_quote,
    "alphavantage": _alphavantage_quote,
}


def _quote(symbol: str) -> dict:
    fn = _QUOTE_PROVIDERS.get(PROVIDER)
    if fn is None:
        raise ValueError(
            f"unknown DATA_PROVIDER={PROVIDER!r} "
            f"(expected one of {sorted(_QUOTE_PROVIDERS)})"
        )
    return fn(symbol)


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #
@mcp.tool()
def get_quotes(symbols: str) -> dict:
    """Get the latest price for one or more US stock tickers.

    Args:
        symbols: Comma-separated tickers, case-insensitive, e.g. "AMD,MSFT,MU".

    Returns:
        JSON keyed by UPPERCASE ticker. Each value is either
        {"price", "currency", "asof", "source"} or {"error": "..."} for a
        ticker that could not be fetched. One bad ticker never fails the batch.
    """
    out: dict = {}
    for raw in symbols.split(","):
        sym = raw.strip().upper()
        if not sym:
            continue
        try:
            out[sym] = _quote(sym)
        except Exception as exc:  # isolate per-ticker failures
            out[sym] = {"error": str(exc)}
    return out


@mcp.tool()
def get_quote_history(symbol: str, range: str = "1mo", interval: str = "1d") -> dict:
    """Historical closes for a ticker, as parallel arrays for charting.

    Always sourced from Yahoo Finance (keyless), regardless of DATA_PROVIDER.

    Args:
        symbol: A single ticker, e.g. "AMD".
        range: Look-back period: 1d, 5d, 1mo, 3mo, 6mo, 1y, 2y, 5y, max.
        interval: Bar size: 1m, 5m, 15m, 30m, 1h, 1d, 1wk, 1mo.

    Returns:
        {"symbol", "dates": [...], "closes": [...]} with dates and closes
        aligned by index. On failure: the same keys plus "error".
    """
    sym = symbol.strip().upper()
    try:
        df = yf.Ticker(sym).history(period=range, interval=interval)
        df = df.dropna(subset=["Close"])
        if df.empty:
            return {"symbol": sym, "dates": [], "closes": [], "error": "no data for range/interval"}

        intraday = interval.endswith(("m", "h"))
        dates = []
        for idx in df.index:
            if intraday:
                idx = idx.tz_convert("UTC") if idx.tzinfo else idx
                dates.append(idx.strftime("%Y-%m-%dT%H:%M:%SZ"))
            else:
                dates.append(idx.strftime("%Y-%m-%d"))
        closes = [round(float(c), 4) for c in df["Close"].tolist()]
        return {"symbol": sym, "dates": dates, "closes": closes}
    except Exception as exc:
        return {"symbol": sym, "dates": [], "closes": [], "error": str(exc)}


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
    print(f"market-data-mcp: provider={PROVIDER} auth={auth_note}")
    print(f"Serving MCP at http://0.0.0.0:{PORT}/mcp")
    uvicorn.run(build_app(), host="0.0.0.0", port=PORT)
