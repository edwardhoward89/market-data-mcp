"""Contract tests for the get_quotes / get_quote_history tools.

These hit the live Yahoo Finance endpoint, so they require network access.
Run:  pip install -r requirements.txt pytest && pytest -q
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import server  # noqa: E402


def _requires_network():
    """Skip gracefully if we can't reach Yahoo (offline CI, etc.)."""
    probe = server.get_quotes("AMD")
    if "error" in probe.get("AMD", {}):
        pytest.skip(f"no network / provider unavailable: {probe['AMD']['error']}")


def test_get_quotes_contract_shape():
    _requires_network()
    out = server.get_quotes("AMD,MSFT")

    # Keyed by UPPERCASE ticker, both requested symbols present.
    assert set(out.keys()) == {"AMD", "MSFT"}

    for sym, q in out.items():
        assert isinstance(q, dict)
        if "error" in q:
            continue
        # Exact contract fields.
        assert set(q) >= {"price", "currency", "asof", "source"}
        assert isinstance(q["price"], (int, float))
        assert isinstance(q["currency"], str)
        assert q["asof"].endswith("Z")  # ISO-8601 UTC
        assert isinstance(q["source"], str)


def test_case_insensitive_and_uppercased_keys():
    _requires_network()
    out = server.get_quotes("amd")
    assert "AMD" in out  # lowercase input -> uppercase key


def test_bad_ticker_is_isolated():
    _requires_network()
    out = server.get_quotes("AMD,ZZZZ_NOT_A_TICKER")
    # A bad ticker must not break the good one.
    assert "AMD" in out
    assert "ZZZZ_NOT_A_TICKER" in out
    assert "error" in out["ZZZZ_NOT_A_TICKER"]


def test_history_parallel_arrays():
    _requires_network()
    h = server.get_quote_history("AMD", range="5d", interval="1d")
    assert h["symbol"] == "AMD"
    assert "dates" in h and "closes" in h
    assert len(h["dates"]) == len(h["closes"])


def test_price_action_shape():
    _requires_network()
    pa = server.get_price_action("AMD")
    if "error" in pa:
        pytest.skip(pa["error"])
    assert pa["symbol"] == "AMD"
    # key analyst fields are present (values may be None when market is closed)
    assert set(pa) >= {"price", "changePct", "gapPct", "vwap", "rvol",
                       "pct52wRange", "marketState", "source"}


def test_volume_scan_ranked_by_rvol():
    _requires_network()
    vs = server.get_volume_scan("AMD,MSFT")
    assert "ranked" in vs and isinstance(vs["ranked"], list)
    rvols = [r["rvol"] for r in vs["ranked"] if r["rvol"] is not None]
    assert rvols == sorted(rvols, reverse=True)  # descending


def test_options_summary_shape():
    _requires_network()
    su = server.get_options_summary("AMD")
    if "error" in su:
        pytest.skip(su["error"])
    assert set(su) >= {"symbol", "underlying", "expiries", "putCallVolumeRatio",
                       "putCallOIRatio", "atmIV", "topFlow"}
    assert isinstance(su["topFlow"], list) and len(su["topFlow"]) <= 5


def test_unusual_options_sorted_and_trimmed():
    _requires_network()
    uo = server.get_unusual_options("AMD", top=5)
    if "error" in uo:
        pytest.skip(uo["error"])
    rows = uo["contracts"]
    assert len(rows) <= 5
    premiums = [r["premium"] for r in rows]
    assert premiums == sorted(premiums, reverse=True)  # default premium sort


def test_options_chain_is_bounded_window():
    _requires_network()
    ch = server.get_options_chain("AMD", around=5)
    if "error" in ch:
        pytest.skip(ch["error"])
    # near-the-money window: at most 2*around rows per side
    assert len(ch["calls"]) <= 10
    assert len(ch["puts"]) <= 10
    assert "availableExpiries" in ch
