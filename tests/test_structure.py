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


class TestFetchStructureUsesRecentWindow:
    """Regression (2026-08-21): ASC LIMIT read the OLDEST candles — structure
    was classified on 2022/2023 data. Must use the MOST RECENT window."""

    def _seed_db_candles(self, monkeypatch, tmp_path, rows_by_tf):
        """Seed the real Candle model in an in-memory DB and point
        SessionLocal at it. rows_by_tf: {tf: [(open_time, o, h, l, c)]}."""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        import src.storage.db as db_mod
        import src.storage.models as models

        engine = create_engine("sqlite:///:memory:")
        models.Base.metadata.create_all(engine)
        TestSession = sessionmaker(bind=engine)
        with TestSession() as s:
            for tf, rows in rows_by_tf.items():
                for ot, o, h, l, c in rows:
                    s.add(models.Candle(
                        symbol="TESTUSDT", interval=tf, open_time=ot,
                        close_time=ot + 86_400_000,
                        open=o, high=h, low=l, close=c, volume=1.0, is_closed=1))
            s.commit()
        monkeypatch.setattr(db_mod, "SessionLocal", TestSession)

    def test_uses_most_recent_not_oldest(self, monkeypatch, tmp_path):
        """100 candles: oldest half FALLS (LH/LL), newest half is a zigzag
        RISE (HH+HL). Reading the oldest window would say DOWN; correct = UP."""
        import src.indicators.structure as st

        def zig_rise(base: float, n: int, t0: int):
            """Rising sawtooth, 7-bar legs (4 up +3, 3 down −3; net +3/leg):
            peaks/troughs 3+ bars apart → 3-3 pivots confirm, HH+HL."""
            rows, level = [], base
            for i in range(n):
                if i % 7 >= 4:  # last 3 bars of each leg: pullback
                    level -= 3.0
                else:           # first 4 bars: rally
                    level += 3.0
                rows.append((t0 + i * 86_400_000, level, level + 1.0,
                             level - 1.0, level))
            return rows

        old = [(1_000_000_000_000 + i * 86_400_000, 200.0 - 2 * i,
                201.0 - 2 * i, 99.0 - 2 * i, 200.0 - 2 * i) for i in range(50)]
        new = zig_rise(100.0, 50, 2_000_000_000_000)
        self._seed_db_candles(monkeypatch, tmp_path, {"1d": old + new,
                                                      "1w": old + new,
                                                      "1M": old + new})
        dfs = st.fetch_structure_dfs("TESTUSDT")
        assert dfs is not None
        # the window actually used must END in the RISING half (close > 115,
        # i.e. past the base 100 + first leg), not in the falling half
        for tf, df in dfs.items():
            assert float(df["close"].iloc[-1]) > 115.0
        label, _ = st.structure_label(dfs["1d"])
        assert label == "UP", f"structure classified on wrong window: {label}"


# ---------------------------------------------------------------------------
# Regression: RANGE stuck on breakout (Gold bug 2026-08-21, crypto-bot 1f48f7b)
# Contracting triangle (falling LHs + rising HLs) + close beyond the last
# opposite swing = legitimate Dow breakout → directional, not RANGE.
# ---------------------------------------------------------------------------

def _triangle_df(breakout: str | None = None) -> pd.DataFrame:
    """Contracting triangle: LHs 145→135 falling, HLs 99→109→119 rising.

    Drift bars 24-26 complete L3's right window BEFORE the breakout bars
    (27-28) — breakout bars must sit OUTSIDE every confirmed pivot's right
    window, else they destroy the very swing they break (fixture v1 bug).
    """
    closes = (
        _seg(150, 150, 4)     # plateau → H0=151 (collapsed)
        + _seg(149, 100, 4)   # dive → L1≈99 @7
        + _seg(101, 144, 4)   # rally → H1≈145 @11
        + _seg(143, 110, 4)   # dive → L2≈109 @15
        + _seg(111, 134, 4)   # rally → H2≈135 @19
        + _seg(133, 120, 4)   # dive → L3≈119 @23
        + _seg(121, 125, 3)   # drift @24-26: completes L3 right window
    )
    df = _df(closes)
    if breakout == "up":      # follow-through above LH 135
        tail = pd.DataFrame(
            {"open": [136.0, 140.0], "high": [138.0, 142.0],
             "low": [135.0, 139.0], "close": [137.0, 141.0]})
    elif breakout == "down":  # follow-through below HL 119
        tail = pd.DataFrame(
            {"open": [118.0, 114.0], "high": [119.0, 115.0],
             "low": [116.0, 112.0], "close": [117.0, 113.0]})
    else:                     # still inside the triangle
        tail = pd.DataFrame(
            {"open": [125.0, 126.0], "high": [127.0, 128.0],
             "low": [124.0, 125.0], "close": [126.0, 127.0]})
    return pd.concat([df, tail], ignore_index=True)


def test_range_breakout_up_is_not_range():
    """Triangle + upside breakout = UP (LH_BROKEN), never RANGE."""
    label, meta = structure_label(_triangle_df(breakout="up"))
    assert label == "UP"
    assert meta["invalidated"] == "LH_BROKEN"


def test_range_breakdown_down_is_not_range():
    """Triangle + downside breakdown = DOWN (HL_BROKEN), never RANGE."""
    label, meta = structure_label(_triangle_df(breakout="down"))
    assert label == "DOWN"
    assert meta["invalidated"] == "HL_BROKEN"


def test_triangle_inside_stays_range():
    """Inside the triangle (no breakout) stays RANGE — fix must not inflate."""
    label, meta = structure_label(_triangle_df())
    assert label == "RANGE"
    assert "invalidated" not in meta
