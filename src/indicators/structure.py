"""
Dow structure indicator: swing pivots → HH/HL/LH/LL labels → 2-of-3 matrix.

Ported VERBATIM from crypto-bot scripts/trendlib.py (e55dd46 + mixin fix
1f48f7b: Dow invalidation also fires on mixed structures — consolidation
breakout is a directional event; validated: 373 flips walk-forward across
10 assets × 3 TFs).

Semantics (decided with Gold 2026-08-18):
- Strict swing pivots: center bar is THE max/min of the 3-3 window (equal
  neighbor ≠ pivot); a pivot only exists `right` bars after the extreme
  (no lookahead).
- Stale pivots don't vote: a pivot leaving <1/4 of window after it is dropped.
- Dow invalidation: HH+HL structure but close < last HL → DOWN now (the new
  swing can't confirm a pivot for `right` bars); mirror for LH_BROKEN.
- 2-of-3 strict majority across 1d/1w/1M: UP×2 → UP, DOWN×2 → DOWN,
  else NONE (1×1, abstentions). RANGE is a real consolidation, not a vote.
"""
from typing import Dict, List, Optional, Tuple
import pandas as pd
from loguru import logger

PIVOT_LEFT = 3
PIVOT_RIGHT = 3
PIVOT_LOOKBACK = 40


def _confirmed_pivots(df: pd.DataFrame, left: int = PIVOT_LEFT,
                       right: int = PIVOT_RIGHT,
                       lookback: int = PIVOT_LOOKBACK
                       ) -> Tuple[List[float], List[float], List[int], List[int]]:
    """Confirmed swing highs/lows: pivot at bar j only exists from j+right on.

    Strict pivot: center bar is THE maximum/minimum of the window (tie with
    neighbor ≠ pivot — avoids plateaus counted as 2 fake HH pivots).

    Returns (highs, lows, pos_h, pos_l) — values and window positions in
    temporal order; adjacent equal values collapsed (plateau = one pivot).
    """
    data = df.tail(lookback).reset_index(drop=True)
    highs, lows, pos_h, pos_l = [], [], [], []
    n = len(data)
    for i in range(left, n - right):
        window_h = data["high"].iloc[i - left:i + right + 1]
        window_l = data["low"].iloc[i - left:i + right + 1]
        if data["high"].iloc[i] == window_h.max():
            highs.append(float(data["high"].iloc[i]))
            pos_h.append(i)
        if data["low"].iloc[i] == window_l.min():
            lows.append(float(data["low"].iloc[i]))
            pos_l.append(i)

    def _dedup(vals: List[float], poss: List[int]) -> Tuple[List[float], List[int]]:
        out_v, out_p = [], []
        for v, p in zip(vals, poss):
            if out_v and v == out_v[-1] and p == out_p[-1] + 1:
                out_p[-1] = p  # extends adjacent plateau
            else:
                out_v.append(v)
                out_p.append(p)
        return out_v, out_p

    hv, hp = _dedup(highs, pos_h)
    lv, lp = _dedup(lows, pos_l)
    return hv, lv, hp, lp


def structure_label(df: pd.DataFrame, left: int = PIVOT_LEFT,
                    right: int = PIVOT_RIGHT,
                    lookback: int = PIVOT_LOOKBACK) -> Tuple[str, Dict]:
    """Classify structure: HH+HL=UP, LH+LL=DOWN, else RANGE/NONE.

    Compares the 2 most recent confirmed pivots on each side. Stale pivot
    (too old in the window) doesn't vote — avoids "UP" sustained by a pivot
    from years ago while the market falls.
    """
    highs, lows, pos_h, pos_l = _confirmed_pivots(df, left, right, lookback)
    meta: Dict = {"highs": highs, "lows": lows, "hh": False, "hl": False,
                  "lh": False, "ll": False, "n_pivots": len(highs) + len(lows)}
    n = len(df.tail(lookback))
    fresh = n - right  # last possible confirmed-pivot position
    while pos_h and fresh - pos_h[-1] > n * 0.75:
        pos_h.pop(); highs.pop()
    while pos_l and fresh - pos_l[-1] > n * 0.75:
        pos_l.pop(); lows.pop()
    meta["n_pivots"] = len(highs) + len(lows)
    if len(highs) >= 2 and len(lows) >= 2:
        hh = highs[-1] > highs[-2]
        hl = lows[-1] > lows[-2]
        lh = highs[-1] < highs[-2]
        ll = lows[-1] < lows[-2]
        meta.update(hh=hh, hl=hl, lh=lh, ll=ll)
        close = float(df["close"].iloc[-1])
        # Dow invalidation: trend holds until the opposite swing breaks.
        # close > last LH → UP; close < last HL → DOWN — ALSO VALID FOR
        # MIXED structures (triangle/expansion): a consolidation breakout
        # is a legitimate Dow event (bug ETH 1d 2026-08-19: close 2328 >
        # LH 1939 labeled RANGE — Gold reported). Only skip when the clean
        # structure already says the same direction.
        if close > highs[-1] and not (hh and hl):
            meta["invalidated"] = "LH_BROKEN" if (lh or hh) else "RANGE_BREAK_UP"
            return "UP", meta
        if close < lows[-1] and not (lh and ll):
            meta["invalidated"] = "HL_BROKEN" if (ll or hl) else "RANGE_BREAK_DOWN"
            return "DOWN", meta
        if hh and hl:
            return "UP", meta
        if lh and ll:
            return "DOWN", meta
        return "RANGE", meta  # pivots exist, mixed structure (real consolidation)
    return "NONE", meta  # insufficient pivots: absent vote, not range


def structure_matrix_2of3(df_1d: pd.DataFrame, df_1w: pd.DataFrame,
                          df_1M: pd.DataFrame) -> Tuple[str, Dict]:
    """Multi-TF direction: structure_label per TF, strict 2-of-3 majority.

    UP×2 → 'UP' (longs: BB lower breach, buy the dip in an uptrend)
    DOWN×2 → 'DOWN' (shorts: BB upper breach, sell the top in a downtrend)
    1×1/NONE/RANGE doesn't count → 'NONE' = no signal on either side.
    RANGE belongs to another setup, not this one.
    """
    lab_1d, m1 = structure_label(df_1d)
    lab_1w, m2 = structure_label(df_1w)
    lab_1M, m3 = structure_label(df_1M)
    matrix = {"1d": lab_1d, "1w": lab_1w, "1M": lab_1M}
    votes = [lab_1d, lab_1w, lab_1M]
    up = votes.count("UP")
    down = votes.count("DOWN")
    if up >= 2:
        direction = "UP"
    elif down >= 2:
        direction = "DOWN"
    else:
        direction = "NONE"
    return direction, {"matrix": matrix, "up": up, "down": down,
                       "pivots": {"1d": m1, "1w": m2, "1M": m3}}


def fetch_structure_dfs(symbol: str) -> Optional[Dict[str, pd.DataFrame]]:
    """Fetch closed candles for 1d/1w/1M from the DB (indexed query).

    Returns {"1d": df, "1w": df, "1M": df} or None if ANY timeframe lacks
    the minimum rows for pivot detection (lookback window).
    """
    from src.storage.db import SessionLocal
    from src.storage.models import Candle
    from sqlalchemy import and_

    out: Dict[str, pd.DataFrame] = {}
    try:
        with SessionLocal() as session:
            for tf in ("1d", "1w", "1M"):
                # DESC + reverse → the MOST RECENT candles (BUG FIX 2026-08-21:
                # ASC LIMIT read the OLDEST window — structure was classified
                # on 2022/2023 data instead of the live chart).
                candles = session.query(Candle).filter(
                    and_(
                        Candle.symbol == symbol,
                        Candle.interval == tf,
                        Candle.is_closed == 1,
                    )
                ).order_by(Candle.open_time.desc()).limit(PIVOT_LOOKBACK + PIVOT_RIGHT).all()
                if len(candles) < PIVOT_LEFT + PIVOT_RIGHT + 2:
                    # Normal state for recently-listed symbols (few weekly/
                    # monthly candles) — debug, not warning: the 5s loop
                    # re-checks breaching symbols continuously.
                    logger.debug(
                        f"Insufficient candles for structure {symbol} {tf}: "
                        f"{len(candles)}")
                    return None
                candles = list(reversed(candles))  # oldest → newest
                out[tf] = pd.DataFrame({
                    "open": [c.open for c in candles],
                    "high": [c.high for c in candles],
                    "low": [c.low for c in candles],
                    "close": [c.close for c in candles],
                })
        return out
    except Exception as e:
        logger.error(f"Failed to fetch structure candles {symbol}: {e}")
        return None
