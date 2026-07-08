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
