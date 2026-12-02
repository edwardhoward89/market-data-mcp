"""
signals.py — pure, network-free analytics over quote/volume/option records.

Every function here takes plain Python lists/dicts (never DataFrames or HTTP
clients) so the whole module is deterministic and unit-testable offline. This
is where the "monetize the pattern" logic lives: relative volume, gaps, VWAP,
put/call ratios, unusual-options ranking, ATM implied vol and max pain.

Keeping it pure also keeps responses *small*: the server turns a 300-row option
chain into a handful of ranked, pre-digested rows before anything crosses the
wire into the model's context.
"""

from __future__ import annotations

from typing import Optional


def _safe_div(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None or b == 0:
        return None
    return a / b


def rvol(today_volume: Optional[float], avg_volume: Optional[float]) -> Optional[float]:
    """Relative volume: today's volume as a multiple of the average.

    RVOL > ~2 means the name is trading on abnormally heavy volume — the single
    most useful "something is happening here" flag for flow-driven analysis.
    """
    r = _safe_div(today_volume, avg_volume)
    return round(r, 2) if r is not None else None


def gap_pct(open_price: Optional[float], prev_close: Optional[float]) -> Optional[float]:
    """Overnight gap: open vs prior close, in percent. Captures the overnight
    repricing that institutional/overnight flow leaves behind."""
    if open_price is None or prev_close is None or prev_close == 0:
        return None
    return round((open_price - prev_close) / prev_close * 100, 2)


def change_pct(price: Optional[float], prev_close: Optional[float]) -> Optional[float]:
    if price is None or prev_close is None or prev_close == 0:
        return None
    return round((price - prev_close) / prev_close * 100, 2)


def vwap(closes: list, volumes: list) -> Optional[float]:
    """Volume-weighted average price over the supplied bars. Price above VWAP =
    buyers in control on the session; below = sellers. Bars with missing data
    are skipped."""
    num = 0.0
    den = 0.0
    for c, v in zip(closes, volumes):
        if c is None or v is None:
            continue
        num += c * v
        den += v
    return round(num / den, 4) if den else None


def pct_position_52w(price: Optional[float], low: Optional[float], high: Optional[float]) -> Optional[float]:
    """Where price sits in its 52-week range, 0 (at the low) to 100 (at the high)."""
    if price is None or low is None or high is None or high == low:
        return None
    pos = (price - low) / (high - low) * 100
    return round(max(0.0, min(100.0, pos)), 1)


# --------------------------------------------------------------------------- #
# Options analytics
# --------------------------------------------------------------------------- #
def _vol(rec: dict) -> float:
    v = rec.get("volume")
    return float(v) if v else 0.0


def _oi(rec: dict) -> float:
    v = rec.get("openInterest")
    return float(v) if v else 0.0


def put_call_volume_ratio(calls: list, puts: list) -> Optional[float]:
    """Total put volume / total call volume for the expiry. >1 = defensive /
    bearish positioning or hedging; <1 = call-heavy / bullish."""
    cv = sum(_vol(c) for c in calls)
    pv = sum(_vol(p) for p in puts)
    r = _safe_div(pv, cv)
    return round(r, 3) if r is not None else None


def put_call_oi_ratio(calls: list, puts: list) -> Optional[float]:
    """Total put open interest / total call open interest (standing positioning)."""
    co = sum(_oi(c) for c in calls)
    po = sum(_oi(p) for p in puts)
    r = _safe_div(po, co)
    return round(r, 3) if r is not None else None


def atm_iv(calls: list, puts: list, underlying: Optional[float]) -> Optional[float]:
    """Average implied vol of the call and put struck nearest the underlying —
    a cheap read on how much movement the market is pricing in."""
    if underlying is None:
        return None

    def nearest_iv(rows: list):
        best = None
        best_d = None
        for r in rows:
            k = r.get("strike")
            iv = r.get("impliedVolatility")
            if k is None or iv is None:
                continue
            d = abs(k - underlying)
            if best_d is None or d < best_d:
                best_d, best = d, iv
        return best

    civ = nearest_iv(calls)
    piv = nearest_iv(puts)
    vals = [v for v in (civ, piv) if v is not None]
    if not vals:
        return None
    return round(sum(vals) / len(vals), 4)


def max_pain(calls: list, puts: list) -> Optional[float]:
    """Strike at which the total in-the-money value of all open options is
    smallest — i.e. where the most option premium expires worthless. Often acts
    as a magnet into expiry. Computed over the union of listed strikes using
    open interest."""
    strikes = sorted({r["strike"] for r in calls + puts if r.get("strike") is not None})
    if not strikes:
        return None

    def oi_at(rows: list) -> dict:
        d: dict = {}
        for r in rows:
            k = r.get("strike")
            if k is None:
                continue
            d[k] = d.get(k, 0.0) + _oi(r)
        return d

    call_oi = oi_at(calls)
    put_oi = oi_at(puts)

    best_strike = None
    best_pain = None
    for s in strikes:
        pain = 0.0
        for k, oi in call_oi.items():
            if s > k:
                pain += (s - k) * oi
        for k, oi in put_oi.items():
            if s < k:
                pain += (k - s) * oi
        if best_pain is None or pain < best_pain:
            best_pain, best_strike = pain, s
    return best_strike


def rank_unusual(
    rows: list,
    side: str,
    top: int = 10,
    min_vol_oi: float = 1.0,
    min_volume: int = 100,
    sort: str = "premium",
) -> list:
    """Rank contracts by how unusual their activity is.

    Two things make option flow worth noticing, and both are returned on every
    row so you can sort either way:
      * premium  — estimated dollars traded (volume * lastPrice * 100): the
        size of the bet. This is the default sort — hardest to game and the
        truest "where did the money go".
      * volOI    — volume / open interest. >= 1 means at least as many contracts
        changed hands today as were open going in: the fingerprint of *fresh*
        positioning. Great signal, but it explodes when OI is tiny, so it's the
        alternate sort, not the default.

    A contract must clear both `min_volume` (absolute liquidity) and
    `min_vol_oi` to qualify. Returns a compact, already-sorted, trimmed list —
    this is what keeps option output cheap in tokens.

    Args:
        sort: "premium" (default) or "voloi".
    """
    out = []
    for r in rows:
        vol = _vol(r)
        if vol < min_volume:
            continue
        oi = _oi(r)
        vol_oi = vol / oi if oi > 0 else vol  # no OI => treat all volume as new
        if vol_oi < min_vol_oi:
            continue
        last = r.get("lastPrice") or 0.0
        out.append(
            {
                "side": side,
                "strike": r.get("strike"),
                "expiry": r.get("expiry"),
                "volume": int(vol),
                "openInterest": int(oi),
                "volOI": round(vol_oi, 2),
                "last": round(last, 2),
                "iv": round(r["impliedVolatility"], 4) if r.get("impliedVolatility") is not None else None,
                "premium": round(vol * last * 100),  # one contract = 100 shares
                "itm": r.get("inTheMoney"),
            }
        )
    if sort == "voloi":
        out.sort(key=lambda x: (x["volOI"], x["premium"]), reverse=True)
    else:
        out.sort(key=lambda x: (x["premium"], x["volOI"]), reverse=True)
    return out[:top]


def near_the_money(rows: list, underlying: Optional[float], around: int = 8) -> list:
    """Return only the `around` strikes on each side of the underlying, trimmed
    to the fields that matter. Bounds the payload so a chain stays readable."""
    if underlying is None:
        return rows[:around * 2]
    rows = [r for r in rows if r.get("strike") is not None]
    rows.sort(key=lambda r: abs(r["strike"] - underlying))
    picked = rows[: around * 2]
    picked.sort(key=lambda r: r["strike"])
    for r in picked:
        iv = r.get("impliedVolatility")
        if iv is not None:
            r["impliedVolatility"] = round(iv, 4)
    return picked
