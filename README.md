# market-data-mcp

A **remote MCP server** for **live, free market data** — price action, volume,
and options — for use as a custom connector in **Claude / Cowork (claude.ai)**.

Built for flow-driven equity analysis: it doesn't just return prices, it returns
the **signals** — relative volume, overnight gaps, VWAP, put/call ratios, implied
vol, max pain, and the biggest / most unusual option flow.

Cowork only accepts *remote* MCP connectors — a public `https://` URL. This server
uses **streamable-HTTP** transport so it can be deployed to a public URL and added
as a custom connector. Endpoint path is `/mcp` → the connector URL is `<public-url>/mcp`.

### Three design goals

1. **Free.** Everything comes from Yahoo's keyless endpoints — the `chart` JSON
   endpoint (price, volume, history, intraday) and the options endpoint via
   `yfinance`. No API key, no brokerage account, read-only.
2. **Reliable.** A managed HTTP session with **retry + backoff**, **dual-host
   failover** (query1/query2), **short-TTL caching** (so repeated calls don't
   refetch and we stay under rate limits), and a shared `yfinance` session that
   pays Yahoo's cookie/crumb cost once. One bad ticker never fails a batch.
3. **Token-cheap.** The server computes the analytics **server-side** and returns
   small digests — not raw 300-row option chains. A full options positioning
   read is ~1 KB, not ~40 KB. That's the whole point: your model's context
   doesn't get flooded, so you can actually ask lots of questions.

---

## Tools

| Tool | What it returns | Typical size |
|------|-----------------|-------------|
| `get_quotes(symbols)` | Latest price + change + volume per ticker | tiny |
| `get_quote_history(symbol, range, interval)` | Parallel `dates`/`closes` for charting | small |
| `get_price_action(symbol)` | One-call snapshot: gap %, VWAP + above/below, RVOL, 52-week position, day range | ~0.4 KB |
| `get_volume_scan(symbols)` | Watchlist ranked by **relative volume** (abnormal-volume screen) | small |
| `get_options_summary(symbol, expiries)` | Put/call volume & OI ratios, ATM IV, max pain, top 5 flow | ~1 KB |
| `get_unusual_options(symbol, side, top, min_vol_oi, expiries, sort)` | Contracts trading big vs open interest, with $ premium | ~1 KB |
| `get_options_chain(symbol, expiry, around)` | **Bounded** near-the-money chain window (not the full chain) | bounded |

**Token tip:** reach for `get_options_summary` / `get_unusual_options` by default.
Only use `get_options_chain` when you need to eyeball specific strikes — and even
then it returns just the `around` strikes on each side of spot.

### `get_quotes` — contract
Input `{ "symbols": "AMD,MSFT,MU" }` (comma-separated, case-insensitive).
Output, keyed by UPPERCASE ticker:
```json
{
  "AMD":  {"price": 463.70, "currency": "USD", "asof": "2026-12-01T21:00:00Z",
           "source": "Yahoo Finance", "change": 35.92, "changePct": 8.4, "volume": 29721186}
}
```
A per-ticker failure returns `{"TICKER": {"error": "..."}}` and the rest still succeed.

### `get_options_summary` — example output
```json
{
  "symbol": "AMD", "underlying": 463.7, "expiries": ["2026-12-02"],
  "callVolume": 169988, "putVolume": 93453,
  "putCallVolumeRatio": 0.55, "putCallOIRatio": 0.713,
  "atmIV": 0.8608, "maxPain": 437.5,
  "topFlow": [ {"side":"put","strike":460.0,"volume":7903,"openInterest":61,
               "volOI":129.56,"last":6.69,"iv":0.868,"premium":5287107,"itm":false} ]
}
```

### `get_unusual_options` — sorting
`sort: "premium"` (default) ranks by dollar size traded — the truest "where did
the money go". `sort: "voloi"` ranks by volume/open-interest — the fingerprint of
*fresh* positioning (but it spikes when OI is tiny, so it's the alternate, not the
default). Every row carries both numbers.

### Calling from a Cowork dashboard
```js
const pa = await window.cowork.callMcpTool("get_price_action", { symbol: "AMD" });
const flow = await window.cowork.callMcpTool("get_unusual_options", { symbol: "AMD", top: 10 });
```

---

## Configuration (environment variables)

| Var          | Default | Purpose |
|--------------|---------|---------|
| `PORT`       | `8000`  | Port to bind. Most hosts inject this. |
| `AUTH_TOKEN` | —       | If set, requests must send `Authorization: Bearer <token>`. |

No data-provider keys: the server is keyless Yahoo by design. (Want a second
independent source for extra resilience? `providers.py` is the one place to add a
fallback — e.g. a keyed Finnhub quote path — behind the same cache/retry layer.)

---

## 1. Run locally

```bash
pip install -r requirements.txt
python server.py
# -> Serving MCP at http://0.0.0.0:8000/mcp
```

Quick health check:
```bash
curl http://localhost:8000/health          # -> ok
```

### Prove the tool returns the contract shape (curl)
MCP is a JSON-RPC handshake, so a raw quote call is two steps. Easiest proof is the
test suite (below). To exercise the transport directly, initialize then call the tool
(streamable-HTTP requires the `text/event-stream` accept header):

```bash
curl -sN http://localhost:8000/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
```
(The tests call the tools directly and assert the exact shape — that's the fastest check.)

---

## 2. Quick public test (Cloudflare tunnel, ~2 min, no account)

With `python server.py` running, in another terminal:

```bash
# install cloudflared first (https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/)
cloudflared tunnel --url http://localhost:8000
```

It prints a public URL like `https://random-words.trycloudflare.com`.
Your connector URL is that **+ `/mcp`**:

```
https://random-words.trycloudflare.com/mcp
```

> The tunnel URL dies when you close the terminal — great for testing, not permanent.
> For an always-on URL, deploy (next section).

---

## 3. Deploy to a public https URL (always-on, free tier)

You need a public URL Claude can reach. Any of these free tiers work; each gives you
`https://<something>` — your connector URL is that **+ `/mcp`**.

### Render (simplest — uses `render.yaml`)
1. Push this repo to GitHub.
2. Render → **New + → Blueprint** → pick the repo. It reads `render.yaml`.
3. (Optional) In the service's **Environment**, set `AUTH_TOKEN` and, if using a paid
   provider, `DATA_PROVIDER` + `API_KEY`.
4. Deploy. Your URL is `https://<name>.onrender.com` → connector = `.../mcp`.
   *(Free instances sleep when idle; the first request after a nap wakes it in ~30s.)*

### Railway
1. Push to GitHub → Railway → **New Project → Deploy from repo**.
2. It detects the `Dockerfile`. Set env vars as needed. Railway sets `PORT` for you.
3. **Settings → Networking → Generate Domain** → connector = `https://<domain>/mcp`.

### Fly.io (uses `fly.toml` + `Dockerfile`)
```bash
fly launch --no-deploy      # accept the included fly.toml
fly secrets set AUTH_TOKEN=your-long-random-token   # optional but recommended
fly deploy
```
Connector = `https://<app>.fly.dev/mcp`.

**Start command everywhere:** `python server.py` (the Docker image already runs it).

---

## 4. Add it in Claude → Settings → Connectors

1. Claude → **Settings → Connectors → Add custom connector**.
2. **Name:** `Market Data` (anything).
3. **URL:** paste your endpoint — the public URL **plus `/mcp`**, e.g.
   `https://your-app.onrender.com/mcp`.
4. If you set `AUTH_TOKEN`: open **Advanced settings** and put the token where it asks
   for the bearer token / `Authorization` header (send header `Authorization: Bearer <token>`).
   Leave OAuth Client ID/Secret blank — this server uses a static bearer token, not OAuth.
5. **Save.** Then ask Claude to *"refresh live quotes"* — it will call `get_quotes`.

---

## 5. Tests

```bash
pip install -r requirements.txt pytest
pytest -q
```
Two layers:
- **`test_signals.py`** — pure analytics (RVOL, gaps, VWAP, put/call ratios, unusual-
  options ranking, max pain). No network; always runs.
- **`test_contract.py`** — live output shapes for every tool (uppercase quote keys,
  per-ticker error isolation, ranked/trimmed option output, bounded chain window).
  Hits Yahoo, so it **skips automatically** when there's no network.

---

## Security

- **Read-only public quotes.** No account, no brokerage credentials, ever. Do not extend
  this server to touch trading or account APIs.
- **Lock it down** by setting `AUTH_TOKEN` — every request then needs
  `Authorization: Bearer <token>`, which you configure once in the connector's Advanced
  settings. `/health` stays open for platform health checks.
- Store `API_KEY` / `AUTH_TOKEN` as host **secrets/env vars**, never in the repo.
- Optionally restrict inbound traffic to Anthropic's IP ranges at your host/proxy for
  defense in depth.
