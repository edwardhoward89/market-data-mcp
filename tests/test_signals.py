"""Pure unit tests for signals.py — no network, always run.

These lock in the analytics math (RVOL, gaps, VWAP, put/call ratios, unusual-
options ranking, max pain) independently of any live data source.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import signals as S  # noqa: E402


def test_rvol_and_gap_and_change():
    assert S.rvol(200, 100) == 2.0
    assert S.rvol(100, 0) is None
    assert S.rvol(100, None) is None
    assert S.gap_pct(102, 100) == 2.0
    assert S.gap_pct(None, 100) is None
    assert S.change_pct(110, 100) == 10.0


def test_vwap_skips_missing():
    # (10*100 + 20*300) / (100+300) = 7000/400 = 17.5
    assert S.vwap([10, 20, None], [100, 300, 500]) == 17.5
    assert S.vwap([], []) is None


def test_pct_position_52w_clamps():
    assert S.pct_position_52w(50, 0, 100) == 50.0
    assert S.pct_position_52w(0, 0, 100) == 0.0
    assert S.pct_position_52w(100, 0, 100) == 100.0
    assert S.pct_position_52w(50, 100, 100) is None  # degenerate range


def test_put_call_ratios():
    calls = [{"volume": 100, "openInterest": 1000}]
    puts = [{"volume": 50, "openInterest": 500}]
    assert S.put_call_volume_ratio(calls, puts) == 0.5
    assert S.put_call_oi_ratio(calls, puts) == 0.5


def test_atm_iv_picks_nearest_strike():
    calls = [{"strike": 90, "impliedVolatility": 0.5},
             {"strike": 100, "impliedVolatility": 0.4}]
    puts = [{"strike": 100, "impliedVolatility": 0.6},
            {"strike": 120, "impliedVolatility": 0.9}]
    # nearest to 101 is strike 100 on both sides -> avg(0.4, 0.6) = 0.5
    assert S.atm_iv(calls, puts, 101) == 0.5


def test_max_pain_is_lowest_total_pain_strike():
    # Heavy call OI at 110, heavy put OI at 90. Pain minimized between them.
    calls = [{"strike": 110, "openInterest": 1000}]
    puts = [{"strike": 90, "openInterest": 1000}]
    mp = S.max_pain(calls, puts)
    assert mp in (90, 110)  # with only two strikes, min pain sits at one end


def test_rank_unusual_premium_vs_voloi_sort():
    rows = [
        # big, liquid, modest vol/OI -> wins on premium
        {"strike": 100, "volume": 10000, "openInterest": 5000, "lastPrice": 5.0,
         "impliedVolatility": 0.3, "inTheMoney": False, "expiry": "x"},
        # small vol but zero OI -> huge vol/OI, tiny premium
        {"strike": 200, "volume": 150, "openInterest": 0, "lastPrice": 0.2,
         "impliedVolatility": 0.3, "inTheMoney": False, "expiry": "x"},
    ]
    by_prem = S.rank_unusual(rows, "call", top=5, sort="premium")
    assert by_prem[0]["strike"] == 100  # dollar size leads
    by_voloi = S.rank_unusual(rows, "call", top=5, sort="voloi")
    assert by_voloi[0]["strike"] == 200  # freshness leads
    # premium is computed as volume*last*100
    assert by_prem[0]["premium"] == 10000 * 5.0 * 100


def test_rank_unusual_respects_min_volume():
    rows = [{"strike": 100, "volume": 10, "openInterest": 1, "lastPrice": 1.0,
             "impliedVolatility": 0.3, "inTheMoney": False, "expiry": "x"}]
    assert S.rank_unusual(rows, "call", min_volume=100) == []


def test_near_the_money_window_and_rounds_iv():
    rows = [{"strike": s, "impliedVolatility": 0.123456789} for s in range(90, 112, 2)]
    picked = S.near_the_money(rows, underlying=100, around=2)
    assert len(picked) == 4
    assert picked == sorted(picked, key=lambda r: r["strike"])
    assert all(r["impliedVolatility"] == 0.1235 for r in picked)
