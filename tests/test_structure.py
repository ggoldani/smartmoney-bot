"""Tests for Dow structure indicator (pivot swing labels + 2-of-3 matrix).

Ported from crypto-bot trendlib (validated: 373 flips walk-forward, e55dd46).
"""
import pandas as pd

from src.indicators.structure import (
    _confirmed_pivots,
    structure_label,
    structure_matrix_2of3,
)


def _seg(a: float, b: float, n: int) -> list[float]:
    """Linear segment a→b inclusive, n points (monotonic ramps → no spurious pivots)."""
    if n == 1:
        return [a]
    step = (b - a) / (n - 1)
    return [round(a + i * step, 2) for i in range(n)]


def _df(closes) -> pd.DataFrame:
    """Build OHLC df from closes: high=close+1, low=close-1."""
    cs = [float(c) for c in closes]
    return pd.DataFrame({
        "open": cs,
        "high": [c + 1.0 for c in cs],
        "low": [c - 1.0 for c in cs],
        "close": cs,
    })


def _up_df() -> pd.DataFrame:
    """Clear uptrend: HH+HL. Swings 4 bars apart (3-3 pivots confirm)."""
    closes = (
        _seg(100, 120, 4)    # ramp → H1=120 @3
        + _seg(119, 110, 4)  # pullback → L1=110 @7
        + _seg(111, 130, 4)  # rally → H2=130 @11
        + _seg(129, 115, 4)  # pullback → L2=115 @15
        + _seg(116, 140, 4)  # rally → H3=140 @19
        + _seg(139, 132, 4)  # gentle drift, close 132 > L2
    )
    return _df(closes)


def _down_df() -> pd.DataFrame:
    """Clear downtrend: LH+LL (mirror of _up_df)."""
    closes = (
        _seg(200, 180, 4)    # → L1=180 @3
        + _seg(181, 190, 4)  # → H1=190 @7
        + _seg(189, 160, 4)  # → L2=160 @11
        + _seg(161, 170, 4)  # → H2=170 @15
        + _seg(169, 140, 4)  # → L3=140 @19
        + _seg(141, 150, 4)  # close 150 < LH
    )
    return _df(closes)


def _range_df() -> pd.DataFrame:
    """Rising lows + falling highs (diverging triangle) → RANGE."""
    closes = (
        _seg(10, 20, 4)      # → H1=20 @3
        + _seg(19, 11, 4)    # → L1=11 @7
        + _seg(12, 19, 4)    # → H2=19 @11 (LH)
        + _seg(18, 12, 4)    # → L2=12 @15 (HL)
        + _seg(13, 18, 4)    # drift
    )
    return _df(closes)


def _broken_up_df() -> pd.DataFrame:
    """UP structure but close CRASHES below last HL → Dow invalidation."""
    df = _up_df()
    df.iloc[-1, df.columns.get_loc("close")] = 90.0
    df.iloc[-1, df.columns.get_loc("low")] = 89.0
    return df


class TestConfirmedPivots:
    """Strict swing pivot detection (3-3, no lookahead, plateaus collapse)."""

    def test_detects_swing_highs_and_lows(self):
        df = _up_df()
        highs, lows, _, _ = _confirmed_pivots(df, 3, 3, 40)
        assert len(highs) >= 2
        assert len(lows) >= 2
        assert highs[-1] > highs[-2]  # HH

    def test_no_lookahead_recent_extreme_not_confirmed(self):
        # Last bar is the extreme, but right=3 needs 3 bars after → no pivot
        closes = _seg(10, 20, 10) + [100.0]
        df = _df(closes)
        highs, _, _, _ = _confirmed_pivots(df, 3, 3, 40)
        assert 101.0 not in highs

    def test_plateau_collapses_to_one_pivot(self):
        # Two equal adjacent maxima → one pivot, not two (no fake HH)
        closes = _seg(10, 30, 8) + [30.0, 29.0] + _seg(28, 20, 6)
        df = _df(closes)
        highs, _, _, _ = _confirmed_pivots(df, 3, 3, 40)
        assert highs.count(31.0) == 1  # 30+1 spread appears once


class TestStructureLabel:
    """HH+HL=UP, LH+LL=DOWN, mixed=RANGE, insufficient=NONE."""

    def test_uptrend(self):
        label, meta = structure_label(_up_df())
        assert label == "UP"
        assert meta["hh"] and meta["hl"]

    def test_downtrend(self):
        label, meta = structure_label(_down_df())
        assert label == "DOWN"
        assert meta["lh"] and meta["ll"]

    def test_range_mixed(self):
        label, _ = structure_label(_range_df())
        assert label == "RANGE"

    def test_insufficient_pivots_none(self):
        label, _ = structure_label(_df(_seg(10, 18, 9)))
        assert label == "NONE"

    def test_stale_pivot_does_not_vote(self):
        # Old big swing outside the recent window must not sustain a label
        closes = [100.0] + [50.0] * 5 + [50.5] * 40
        label, _ = structure_label(_df(closes), lookback=40)
        assert label == "NONE"

    def test_invalidation_hl_broken(self):
        """HH+HL structure but close breaks last HL → DOWN + meta flag."""
        label, meta = structure_label(_broken_up_df())
        assert label == "DOWN"
        assert meta.get("invalidated") == "HL_BROKEN"

    def test_invalidation_lh_broken(self):
        """LH+LL structure but close breaks last LH → UP + meta flag."""
        df = _down_df()
        df.iloc[-1, df.columns.get_loc("close")] = 250.0
        df.iloc[-1, df.columns.get_loc("high")] = 251.0
        label, meta = structure_label(df)
        assert label == "UP"
        assert meta.get("invalidated") == "LH_BROKEN"


class TestMatrix2of3:
    """Strict majority across 1d/1w/1M: 2 votes needed, RANGE/NONE abstain."""

    def test_two_up_votes(self):
        d, meta = structure_matrix_2of3(_up_df(), _up_df(), _down_df())
        assert d == "UP"
        assert meta["matrix"] == {"1d": "UP", "1w": "UP", "1M": "DOWN"}

    def test_two_down_votes(self):
        d, _ = structure_matrix_2of3(_down_df(), _down_df(), _up_df())
        assert d == "DOWN"

    def test_one_one_abstains_none(self):
        flat = _df([10.0] * 30)
        d, _ = structure_matrix_2of3(_up_df(), _down_df(), flat)
        assert d == "NONE"

    def test_range_abstains(self):
        d, meta = structure_matrix_2of3(_up_df(), _range_df(), _up_df())
        assert d == "UP"  # 2 UP votes win, RANGE abstains
        assert meta["matrix"]["1w"] == "RANGE"

    def test_invalidation_flips_tf_vote(self):
        """TF with broken structure votes the invalidated direction."""
        d, meta = structure_matrix_2of3(_broken_up_df(), _broken_up_df(), _up_df())
        assert d == "DOWN"
        assert meta["matrix"]["1d"] == "DOWN"
