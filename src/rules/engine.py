"""
Alert Rules Engine - monitors candles and triggers alerts.
This is the core of the bot's alerting system.
"""
import asyncio
import time
from typing import List, Dict, Set, Optional, TypedDict
from loguru import logger


class CandleData(TypedDict):
    """Candle data structure passed to process_candle."""
    symbol: str
    interval: str
    open_time: int
    close: float
    is_closed: bool

from src.config import (
    get_symbols,
    is_indicator_enabled,
    get_rsi_config,
    get_breakout_config,
    get_alert_config,
    get_bollinger_config,
    get_symbol_alerts,
)
from src.indicators.rsi import analyze_rsi, analyze_rsi_all_timeframes
from src.indicators.breakouts import check_breakout
from src.indicators.bollinger import check_bb_breach, is_price_inside_bands
from src.indicators.structure import fetch_structure_dfs, structure_matrix_2of3
from src.notif.templates import (
    template_rsi_overbought,
    template_rsi_oversold,
    template_rsi_extreme_overbought,
    template_rsi_extreme_oversold,
    template_rsi_multi_tf,
    template_breakout_bull,
    template_breakout_bear,
    template_bb_short,
    template_bb_long,
    template_mega_alert
)
from src.notif.throttle import get_throttler
from src.notif.signal_exporter import export_signal
from src.telegram_bot import send_message_async
from src.storage.db import SessionLocal
from src.storage.models import Candle


class AlertEngine:
    """
    Monitors for new closed candles and triggers alerts based on rules.
    """

    def __init__(self, check_interval: int = 5):
        """
        Args:
            check_interval: How often to check for new candles (seconds)
        """
        self.check_interval = check_interval
        self.running = False

        # Track last processed candle per symbol/interval to avoid duplicates
        self.last_processed: Dict[str, int] = {}  # key: "BTCUSDT_4h", value: open_time

        # Track which candles already triggered alerts (to avoid spam during same candle)
        # key: "BTCUSDT_4h_1762891200000_OVERSOLD", value: True
        self.alerted_candles: Dict[str, bool] = {}

        # Track last condition per symbol/interval to prevent spam
        # key: ("BTCUSDT", "1h", "RSI"), value: "OVERSOLD" | "OVERBOUGHT" | None
        # key: ("BTCUSDT", "1d", "BREAKOUT"), value: "BULL" | "BEAR" | None
        self.last_condition: Dict[tuple, Optional[str]] = {}

        # Consolidation: collect alerts in 6s window, send batched
        self.pending_alerts: List[Dict] = []
        self.consolidation_interval = 6.0  # seconds

        # Track timestamp of alerted candles for TTL cleanup (prevent unbounded growth)
        self.alerted_candles_with_timestamp: Dict[str, float] = {}  # key: alert_key, value: timestamp

        # FIX #1: Track last candle for each symbol/interval (daily summary)
        self.last_candle: Dict[str, Dict] = {}  # key: "symbol_interval", value: {close, timestamp}

        # Load config
        self.rsi_config = get_rsi_config()
        self.breakout_config = get_breakout_config()
        self.alert_config = get_alert_config()
        self.bb_config = get_bollinger_config()
        self.throttler = get_throttler()

        # Divergence processor (encapsulates state + detection logic)
        from src.rules.divergence_processor import DivergenceProcessor
        self.divergence_processor = DivergenceProcessor()

        # Divergence state is initialized asynchronously via initialize()
        self._divergence_initialized = False

    async def initialize(self):
        """
        Async initialization: runs blocking divergence state scan in a thread
        to avoid blocking the event loop.
        """
        if not self._divergence_initialized:
            await asyncio.to_thread(self.divergence_processor.initialize_state)
            self._divergence_initialized = True

    def _get_candle_key(self, symbol: str, interval: str) -> str:
        """Generate unique key for candle tracking."""
        return f"{symbol}_{interval}"

    def _initialize_conditions(self, symbol: str, interval: str, current_price: float, open_time: int):
        """
        Initialize last_condition AND alerted_candles on startup to prevent duplicate alerts.
        Checks current conditions WITHOUT sending alerts, only to populate state.

        CRITICAL: Must mark alerted_candles to prevent alerts if recovery zone resets last_condition.
        """
        # Initialize RSI condition
        if is_indicator_enabled('rsi'):
            rsi_timeframes = self.rsi_config.get('timeframes', [])
            if interval in rsi_timeframes:
                period = self.rsi_config.get('period', 14)
                overbought = self.rsi_config.get('overbought', 70)
                oversold = self.rsi_config.get('oversold', 30)
                result = analyze_rsi(symbol, interval, overbought, oversold, period)
                if result and result.get('condition') != 'NORMAL':
                    condition_key = (symbol, interval, "RSI")
                    alert_key = f"{symbol}_{interval}_{open_time}_{result['condition']}"

                    self.last_condition[condition_key] = result['condition']
                    self.alerted_candles[alert_key] = True
                    self.alerted_candles_with_timestamp[alert_key] = time.time()

                    logger.debug(f"Initialized RSI condition: {symbol} {interval} = {result['condition']}")

        # Initialize Breakout condition
        if is_indicator_enabled('breakout'):
            breakout_timeframes = self.breakout_config.get('timeframes', [])
            if interval in breakout_timeframes:
                margin_pct = self.breakout_config.get('margin_percent', 0.1)
                result = check_breakout(symbol, interval, current_price, open_time, margin_pct)
                if result:
                    condition_key = (symbol, interval, "BREAKOUT")
                    alert_key = f"{symbol}_{interval}_{open_time}_{result['type']}"

                    self.last_condition[condition_key] = result['type']
                    self.alerted_candles[alert_key] = True
                    self.alerted_candles_with_timestamp[alert_key] = time.time()

                    logger.debug(f"Initialized Breakout condition: {symbol} {interval} = {result['type']}")

        # Initialize Bollinger trend-follow condition (prevents retroactive alerts on restart)
        if is_indicator_enabled('bollinger'):
            bb_tf = self.bb_config.get('timeframe', '12h')
            if interval == bb_tf:
                period = self.bb_config.get('period', 14)
                std_mult = self.bb_config.get('std_mult', 2.0)
                buffer_pct = self.bb_config.get('buffer_pct', 0.0)
                result = check_bb_breach(symbol, interval, current_price, period, std_mult, buffer_pct)
                if result:
                    # Determine trend to know which breach direction is "active"
                    trend, _ = self._determine_trend(symbol)
                    condition_key_tuple = (symbol, interval, "BB")
                    if trend == "BEAR" and result["type"] == "UPPER":
                        self.last_condition[condition_key_tuple] = "SHORT"
                        alert_key = f"{symbol}_{interval}_{open_time}_BB_SHORT"
                        self.alerted_candles[alert_key] = True
                        self.alerted_candles_with_timestamp[alert_key] = time.time()
                        logger.debug(f"Initialized BB condition: {symbol} {interval} = SHORT (already breaching)")
                    elif trend == "BULL" and result["type"] == "LOWER":
                        self.last_condition[condition_key_tuple] = "LONG"
                        alert_key = f"{symbol}_{interval}_{open_time}_BB_LONG"
                        self.alerted_candles[alert_key] = True
                        self.alerted_candles_with_timestamp[alert_key] = time.time()
                        logger.debug(f"Initialized BB condition: {symbol} {interval} = LONG (already breaching)")

    async def _process_divergences(self, symbol: str, interval: str, open_time: int):
        """Delegate divergence processing to DivergenceProcessor."""
        if 'divergence' not in get_symbol_alerts(symbol):
            return
        await self.divergence_processor.process(symbol, interval, open_time)

    async def check_for_new_candles(self):
        """
        Check database for latest candles (open OR closed) since last check.
        Returns list of candles to process.
        """
        symbols = get_symbols()

        if not symbols:
            logger.warning("No symbols configured in alert engine")
            return []

        candles_to_process = []

        with SessionLocal() as session:
            # Single query: get latest candle per (symbol, interval)
            from sqlalchemy import func, and_
            subq = session.query(
                Candle.symbol,
                Candle.interval,
                func.max(Candle.open_time).label('max_open_time')
            ).group_by(Candle.symbol, Candle.interval).subquery()

            latest_candles = session.query(Candle).join(
                subq,
                and_(
                    Candle.symbol == subq.c.symbol,
                    Candle.interval == subq.c.interval,
                    Candle.open_time == subq.c.max_open_time
                )
            ).all()

            latest_by_key = {(c.symbol, c.interval): c for c in latest_candles}

            for sym_config in symbols:
                symbol = sym_config["name"]
                timeframes = sym_config["timeframes"]

                if not timeframes:
                    logger.warning(f"No timeframes configured for symbol {symbol}")
                    continue

                for interval in timeframes:
                    key = self._get_candle_key(symbol, interval)
                    last_open_time = self.last_processed.get(key, None)

                    # Lookup from pre-fetched dict (O(1) instead of N queries)
                    candle = latest_by_key.get((symbol, interval))

                    if not candle:
                        continue

                    # Initialize on first run: skip all existing candles, start from next one
                    if last_open_time is None:
                        self.last_processed[key] = candle.open_time
                        # Initialize last_condition to prevent duplicate alerts on restart
                        # (breakouts can persist for days on long timeframes like 1W)
                        self._initialize_conditions(symbol, interval, candle.close, candle.open_time)
                        logger.debug(f"Alert engine initialized for {symbol} {interval}: starting from next candle after {candle.open_time}")
                        continue

                    # Process if:
                    # 1. New candle (open_time > last_processed) OR
                    # 2. Current open candle being updated (open_time == last_processed AND is_closed=False)
                    is_new_candle = candle.open_time > last_open_time
                    is_open_candle_update = (candle.open_time == last_open_time and not candle.is_closed)

                    if is_new_candle or is_open_candle_update:
                        candles_to_process.append({
                            "symbol": candle.symbol,
                            "interval": candle.interval,
                            "open_time": candle.open_time,
                            "close": candle.close,
                            "is_closed": candle.is_closed
                        })

                        # Only update last_processed and clear alerts if it's a NEW candle
                        if is_new_candle:
                            self.last_processed[key] = candle.open_time
                            # Clear alert history for this symbol/interval (new candle started)
                            self._clear_candle_alerts(symbol, interval, last_open_time)

        if candles_to_process:
            logger.debug(f"Processing {len(candles_to_process)} candles (open or closed)")

        return candles_to_process

    def _clear_candle_alerts(self, symbol: str, interval: str, old_open_time: int):
        """Clear alert flags and conditions for old candle when new candle starts."""
        # Clear alerted_candles flags for the old candle
        prefix = f"{symbol}_{interval}_{old_open_time}_"
        keys_to_remove = [k for k in self.alerted_candles.keys() if k.startswith(prefix)]
        for key in keys_to_remove:
            del self.alerted_candles[key]
            # Also remove from timestamp dict
            self.alerted_candles_with_timestamp.pop(key, None)

        # Reset last_condition for BREAKOUT (allows new alerts on new candle)
        # RSI keeps last_condition (uses recovery zone instead)
        breakout_key = (symbol, interval, "BREAKOUT")
        if breakout_key in self.last_condition:
            self.last_condition[breakout_key] = None
            logger.debug(f"Reset breakout condition for new candle: {symbol} {interval}")

        if keys_to_remove:
            logger.debug(f"Cleared {len(keys_to_remove)} alert flags for old candle")

    def _get_rsi_template(self, condition: str):
        """Return template function for RSI condition"""
        if condition == "EXTREME_OVERBOUGHT":
            return template_rsi_extreme_overbought
        elif condition == "EXTREME_OVERSOLD":
            return template_rsi_extreme_oversold
        elif condition == "OVERBOUGHT":
            return template_rsi_overbought
        elif condition == "OVERSOLD":
            return template_rsi_oversold
        return None

    def _get_breakout_template(self, breakout_type: str):
        """Return template function for breakout type"""
        return template_breakout_bull if breakout_type == "BULL" else template_breakout_bear

    def _get_bb_template(self, bb_type: str):
        """Return template function for BB trend-follow type."""
        return template_bb_short if bb_type == "SHORT" else template_bb_long

    def _determine_trend(self, symbol: str) -> tuple[Optional[str], Optional[dict]]:
        """
        Determine trend from Dow structure 1d/1w/1M, strict 2-of-3 majority
        (replaces RSI(1M)-only from strategy v2 — too simplistic).

        Ported from crypto-bot trendlib (e55dd46): strict swing pivots 3-3,
        stale-pivot filter, Dow invalidation (close breaks last HL/LH → flip).

        Returns:
            (trend, structure) where trend is "BULL", "BEAR", or None
            (2-of-3 not reached — no signal on either side), and structure
            carries the per-TF matrix {"1d": .., "1w": .., "1M": ..} plus
            invalidation flags for template context.
        """
        dfs = fetch_structure_dfs(symbol)
        if dfs is None:
            return None, None

        direction, meta = structure_matrix_2of3(dfs["1d"], dfs["1w"], dfs["1M"])
        structure = {
            "matrix": meta["matrix"],
            "invalidated": [tf for tf, m in meta["pivots"].items()
                            if m.get("invalidated")],
        }
        if direction == "UP":
            return "BULL", structure
        if direction == "DOWN":
            return "BEAR", structure
        return None, structure

    def _get_rsi_severity(self, condition: str) -> int:
        """
        Get severity level of RSI condition.
        Only permits transition when severity increases (normal → oversold → extreme_oversold).
        Once in oversold/overbought family, must return to recovery zone to reset.

        Returns:
            0: NORMAL (not in any family)
            1: OVERSOLD or OVERBOUGHT (base level)
            2: EXTREME_OVERSOLD or EXTREME_OVERBOUGHT (highest level)
        """
        if condition in ("OVERSOLD", "OVERBOUGHT"):
            return 1
        elif condition in ("EXTREME_OVERSOLD", "EXTREME_OVERBOUGHT"):
            return 2
        return 0

    def _is_repeated_condition(self, tracker_key: str, current_condition: str) -> bool:
        """
        Check if should block alert based on last condition severity.
        Permits transition only if severity increases (OVERSOLD → EXTREME_OVERSOLD).
        Blocks if same severity or lower (prevents re-alerting until recovery zone).
        """
        last_condition = self.last_condition.get(tracker_key)
        if last_condition is None:
            return False  # First alert after recovery zone, permit

        last_severity = self._get_rsi_severity(last_condition)
        current_severity = self._get_rsi_severity(current_condition)

        # Only permit if severity increases (e.g., OVERSOLD(1) → EXTREME_OVERSOLD(2))
        if current_severity > last_severity:
            return False  # Permit escalation

        # Block if same severity, lower severity, or not in same family
        # Must return to recovery zone to reset
        return True

    def _check_throttle_and_mark(self, condition_key: str, alert_key: str,
                                 tracker_key: str = None, condition: str = None) -> bool:
        """
        Check if alert is throttled and mark as alerted if so.
        Returns True if can send, False if throttled.
        """
        can_send, reason = self.throttler.can_send_alert(condition_key)
        if not can_send:
            logger.info(f"Alert throttled: {condition_key}")
            # Mark as alerted to prevent retry on next cycle
            self.alerted_candles[alert_key] = True
            self.alerted_candles_with_timestamp[alert_key] = time.time()

            # Mark last_condition to activate anti-spam/recovery logic even when throttled
            if tracker_key and condition:
                self.last_condition[tracker_key] = condition

            return False
        return True

    def _collect_single_alert(self, alert_type: str, condition: str, symbol: str,
                             interval: str, open_time: int, result: Dict,
                             tracker_key: str, condition_key: str,
                             template_func) -> None:
        """
        Collect single alert to pending queue.
        Alert dict includes type-specific fields from result.
        """
        alert_key = f"{symbol}_{interval}_{open_time}_{condition}"

        # Mark as alerted IMMEDIATELY to prevent reprocessing
        self.alerted_candles[alert_key] = True
        self.alerted_candles_with_timestamp[alert_key] = time.time()

        # CRITICAL FIX: Mark last_condition IMMEDIATELY when collecting alert
        # This prevents duplicate alerts in same candle before send completes
        # Without this, multiple loops collect same alert before last_condition is set
        self.last_condition[tracker_key] = condition

        # Build alert dict with common fields
        alert_dict = {
            'type': alert_type,
            'condition': condition,
            'symbol': symbol,
            'interval': interval,
            'open_time': open_time,
            'alert_key': alert_key,
            'condition_key': condition_key,
            'tracker_key': tracker_key,
            'template_func': template_func,
        }

        # Add type-specific fields from result
        if alert_type == 'RSI':
            alert_dict['rsi'] = result.get('rsi')
            alert_dict['price'] = result.get('price')
        elif alert_type == 'BREAKOUT':
            alert_dict['price'] = result.get('price')
            alert_dict['prev_high'] = result.get('prev_high')
            alert_dict['prev_low'] = result.get('prev_low')
            alert_dict['change_pct'] = result.get('change_pct')
        elif alert_type == 'BB':
            alert_dict['price'] = result.get('price')
            alert_dict['bb_upper'] = result.get('bb_upper')
            alert_dict['bb_lower'] = result.get('bb_lower')
            alert_dict['bb_middle'] = result.get('bb_middle')
            alert_dict['effective_band'] = result.get('effective_band')
            alert_dict['rsi_1M'] = result.get('rsi_1M')
            alert_dict['structure_matrix'] = result.get('structure_matrix')
            alert_dict['structure_invalidated'] = result.get('structure_invalidated')

        self.pending_alerts.append(alert_dict)

    def _collect_rsi_alert(self, symbol: str, interval: str, open_time: int):
        """
        Check RSI and collect alert if valid (doesn't send, just validates).
        Returns alert dict if should be sent, None otherwise.
        """
        if not is_indicator_enabled('rsi'):
            return

        if 'rsi' not in get_symbol_alerts(symbol):
            return

        rsi_timeframes = self.rsi_config.get('timeframes', [])
        if interval not in rsi_timeframes:
            return

        period = self.rsi_config.get('period', 14)
        overbought = self.rsi_config.get('overbought', 70)
        oversold = self.rsi_config.get('oversold', 30)

        result = analyze_rsi(symbol, interval, overbought, oversold, period)
        if not result:
            return

        # Validate required keys in result
        required_keys = {'rsi', 'condition', 'price'}
        if not all(k in result for k in required_keys):
            logger.warning(f"RSI result missing required keys. Expected {required_keys}, got {set(result.keys())}")
            return

        condition_tracker_key = (symbol, interval, "RSI")
        current_condition = result["condition"]
        current_rsi = result["rsi"]
        last_condition = self.last_condition.get(condition_tracker_key)

        # Load recovery zone from config (prevents spam on reversals)
        recovery_config = self.rsi_config.get('recovery_zone', {})
        recovery_lower = recovery_config.get('lower', 35)  # Safe default
        recovery_upper = recovery_config.get('upper', 65)  # Safe default

        # RSI entered recovery zone? Reset state to allow new alerts
        if recovery_lower <= current_rsi <= recovery_upper:
            if last_condition is not None:
                logger.debug(f"RSI recovery: {symbol} {interval} RSI={current_rsi:.2f}")
                self.last_condition[condition_tracker_key] = None
            return

        # RSI is in NORMAL range but outside recovery zone (shouldn't happen with proper config, but handle it)
        if current_condition == "NORMAL":
            return

        # ANTI-SPAM: Same condition persists = skip
        if self._is_repeated_condition(condition_tracker_key, current_condition):
            logger.debug(f"Anti-spam: {symbol} {interval} still {current_condition}")
            return

        # Already alerted for this candle
        alert_key = f"{symbol}_{interval}_{open_time}_{current_condition}"
        if alert_key in self.alerted_candles:
            return

        # Check throttle (and mark as alerted if throttled)
        condition_key = f"RSI_{current_condition}_{symbol}_{interval}"
        if not self._check_throttle_and_mark(condition_key, alert_key, condition_tracker_key, current_condition):
            return

        # Collect alert using helper (marks as alerted and adds to pending queue)
        self._collect_single_alert(
            alert_type='RSI',
            condition=current_condition,
            symbol=symbol,
            interval=interval,
            open_time=open_time,
            result=result,
            tracker_key=condition_tracker_key,
            condition_key=condition_key,
            template_func=self._get_rsi_template(current_condition)
        )

    def _collect_breakout_alert(self, symbol: str, interval: str,
                               current_price: float, open_time: int):
        """
        Check for breakout and collect alert if valid (doesn't send).
        """
        if not is_indicator_enabled('breakout'):
            return

        if 'breakout' not in get_symbol_alerts(symbol):
            return

        breakout_timeframes = self.breakout_config.get('timeframes', [])
        if interval not in breakout_timeframes:
            return

        margin_pct = self.breakout_config.get('margin_percent', 0.1)
        result = check_breakout(symbol, interval, current_price, open_time, margin_pct)

        if not result:
            # Price back in range - do NOT reset last_condition during open candle
            # This prevents spam from price oscillations within same candle
            # last_condition will be cleared when new candle starts (via _clear_candle_alerts)
            return

        # Validate required keys in result
        required_keys = {'type', 'price', 'change_pct'}
        if not all(k in result for k in required_keys):
            logger.warning(f"Breakout result missing required keys. Expected {required_keys}, got {set(result.keys())}")
            return

        # Validate type-specific keys
        breakout_type = result['type']
        if breakout_type == 'BULL' and 'prev_high' not in result:
            logger.warning(f"BULL breakout missing prev_high. Got {set(result.keys())}")
            return
        if breakout_type == 'BEAR' and 'prev_low' not in result:
            logger.warning(f"BEAR breakout missing prev_low. Got {set(result.keys())}")
            return

        condition_tracker_key = (symbol, interval, "BREAKOUT")
        last_breakout = self.last_condition.get(condition_tracker_key)

        current_breakout_type = result['type']

        # ANTI-SPAM: Same breakout persists = skip
        if last_breakout == current_breakout_type:
            logger.debug(f"Anti-spam: {symbol} {interval} still {current_breakout_type}")
            return

        # Already alerted for this candle
        alert_key = f"{symbol}_{interval}_{open_time}_{current_breakout_type}"
        if alert_key in self.alerted_candles:
            return

        # Check throttle (and mark as alerted if throttled)
        condition_key = f"BREAKOUT_{current_breakout_type}_{symbol}_{interval}"
        if not self._check_throttle_and_mark(condition_key, alert_key, condition_tracker_key, current_breakout_type):
            return

        # Collect alert using helper (marks as alerted and adds to pending queue)
        self._collect_single_alert(
            alert_type='BREAKOUT',
            condition=current_breakout_type,
            symbol=symbol,
            interval=interval,
            open_time=open_time,
            result=result,
            tracker_key=condition_tracker_key,
            condition_key=condition_key,
            template_func=self._get_breakout_template(current_breakout_type)
        )

    def _collect_bb_alert(self, symbol: str, interval: str, current_price: float, open_time: int):
        """
        Check BB trend-follow condition and collect alert if valid.
        Anti-spam: state resets only when price returns inside bands (not on new candle).
        """
        if not is_indicator_enabled('bollinger'):
            return

        if 'bb' not in get_symbol_alerts(symbol):
            return

        bb_tf = self.bb_config.get('timeframe', '12h')
        if interval != bb_tf:
            return

        period = self.bb_config.get('period', 21)
        std_mult = self.bb_config.get('std_mult', 2.0)
        buffer_pct = self.bb_config.get('buffer_pct', 0.0)

        tracker_key = (symbol, interval, "BB")
        last_bb = self.last_condition.get(tracker_key)

        # ANTI-SPAM RESET: if currently in breach state, check if price returned inside bands
        if last_bb is not None:
            if is_price_inside_bands(symbol, interval, current_price, period, std_mult):
                logger.debug(f"BB reset: {symbol} {interval} price returned inside bands")
                self.last_condition[tracker_key] = None
            return  # Either still breaching (skip) or just reset (wait for new breach)

        # Not in breach state — check for new breach
        result = check_bb_breach(symbol, interval, current_price, period, std_mult, buffer_pct)
        if not result:
            return

        # Determine trend (returns (trend, structure) — matrix shown in alert)
        trend, structure = self._determine_trend(symbol)
        if trend is None:
            return  # No 2-of-3 majority, no alert

        # Map breach direction + trend → alert condition
        # BEAR trend + UPPER breach → SHORT (mean reversion short)
        # BULL trend + LOWER breach → LONG (mean reversion long)
        if trend == "BEAR" and result["type"] == "UPPER":
            condition = "SHORT"
        elif trend == "BULL" and result["type"] == "LOWER":
            condition = "LONG"
        else:
            return  # Wrong direction (breach with trend, not against)

        alert_key = f"{symbol}_{interval}_{open_time}_BB_{condition}"
        if alert_key in self.alerted_candles:
            return

        # Throttle
        condition_key = f"BB_{condition}_{symbol}_{interval}"
        if not self._check_throttle_and_mark(condition_key, alert_key, tracker_key, condition):
            return

        # Enrich result with structure matrix + RSI 1M context for template
        result["structure_matrix"] = structure["matrix"] if structure else None
        result["structure_invalidated"] = structure.get("invalidated") if structure else None
        rsi_ctx = analyze_rsi(symbol, "1M", _use_config=False)
        result["rsi_1M"] = rsi_ctx.get("rsi") if rsi_ctx else None

        self._collect_single_alert(
            alert_type='BB',
            condition=condition,
            symbol=symbol,
            interval=interval,
            open_time=open_time,
            result=result,
            tracker_key=tracker_key,
            condition_key=condition_key,
            template_func=self._get_bb_template(condition)
        )

    async def check_multi_tf_consolidation(self, symbol: str):
        """
        Check if multiple timeframes have critical RSI simultaneously.
        If yes, send consolidated alert instead of individual alerts.
        """
        if not is_indicator_enabled('rsi'):
            return

        if 'rsi' not in get_symbol_alerts(symbol):
            return

        if not self.alert_config.get('consolidate_multi_tf', False):
            return

        # Analyze all RSI timeframes
        rsi_timeframes = self.rsi_config.get('timeframes', [])
        period = self.rsi_config.get('period', 14)
        overbought = self.rsi_config.get('overbought', 70)
        oversold = self.rsi_config.get('oversold', 30)

        critical_conditions = analyze_rsi_all_timeframes(
            symbol, rsi_timeframes, overbought, oversold, period
        )

        # Only consolidate if 2+ timeframes critical
        if len(critical_conditions) < 2:
            return

        logger.info(f"Multi-TF alert: {len(critical_conditions)} timeframes critical for {symbol}")

        # Check throttling
        condition_key = f"RSI_MULTI_TF_{symbol}"
        can_send, reason = self.throttler.can_send_alert(condition_key)
        if not can_send:
            logger.info(f"Multi-TF alert throttled: {reason}")
            return

        # Send consolidated alert
        message = template_rsi_multi_tf(critical_conditions)
        success = await send_message_async(message)

        if success:
            self.throttler.record_alert(condition_key)
            logger.info(f"Multi-TF alert sent: {symbol}")

    async def process_candle(self, candle_data: CandleData):
        """
        Process a candle: collect alerts (don't send yet).
        """
        symbol = candle_data["symbol"]
        interval = candle_data["interval"]
        open_time = candle_data["open_time"]
        current_price = candle_data["close"]

        logger.debug(f"Processing candle: {symbol} {interval}")

        # Collect RSI alerts
        self._collect_rsi_alert(symbol, interval, open_time)

        # Collect breakout alerts
        self._collect_breakout_alert(symbol, interval, current_price, open_time)

        # Collect Bollinger trend-follow alerts
        self._collect_bb_alert(symbol, interval, current_price, open_time)

        # NEW: Collect Divergence alerts (Risco 4: inside loop for consistency)
        await self._process_divergences(symbol, interval, open_time)

        # FIX #1: Update last_candle tracking for daily summary
        candle_key = f"{symbol}_{interval}"
        self.last_candle[candle_key] = {
            'close': current_price,
            'timestamp': open_time
        }

    async def _consolidation_timer(self):
        """Timer: send consolidated alerts every 6 seconds and cleanup old alert entries"""
        cleanup_counter = 0
        while self.running:
            await asyncio.sleep(self.consolidation_interval)
            await self._send_consolidated_alerts()

            # Cleanup old alert entries every 10 cycles (60 seconds)
            cleanup_counter += 1
            if cleanup_counter >= 10:
                self._cleanup_old_alert_entries()
                self._cleanup_stale_conditions()
                cleanup_counter = 0

    def _cleanup_old_alert_entries(self):
        """Remove alert entries older than 1 hour to prevent unbounded dict growth"""
        current_time = time.time()
        ttl_seconds = 3600  # 1 hour

        keys_to_remove = []
        for alert_key, timestamp in self.alerted_candles_with_timestamp.items():
            if current_time - timestamp > ttl_seconds:
                keys_to_remove.append(alert_key)

        # Remove from both dicts
        removed_count = 0
        for key in keys_to_remove:
            self.alerted_candles.pop(key, None)
            self.alerted_candles_with_timestamp.pop(key, None)
            removed_count += 1

        if removed_count > 0:
            logger.debug(f"Cleaned up {removed_count} old alert entries (TTL 1h)")

    def _cleanup_stale_conditions(self):
        """Remove condition tracking for symbols/timeframes no longer in config"""
        current_symbols = {s['name'] for s in get_symbols()}
        all_timeframes = set()
        for sym in get_symbols():
            all_timeframes.update(sym['timeframes'])

        keys_to_remove = []
        for key in self.last_condition:
            if isinstance(key, tuple) and len(key) >= 2:
                symbol, tf = key[0], key[1]
                # If symbol not in config, mark for removal
                if symbol not in current_symbols or tf not in all_timeframes:
                    keys_to_remove.append(key)
            elif isinstance(key, str):
                # Clean up legacy string keys if any exist
                keys_to_remove.append(key)

        for key in keys_to_remove:
            del self.last_condition[key]

        if keys_to_remove:
            logger.debug(f"Cleaned up {len(keys_to_remove)} stale condition entries")

    async def _send_consolidated_alerts(self):
        """Send pending alerts: single or mega-alert"""
        if not self.pending_alerts:
            return

        # Check hourly throttle (global)
        hourly_count = self.throttler.global_history.count_in_last_hour()
        if hourly_count >= self.throttler.max_alerts_per_hour:
            logger.warning(f"Hourly limit reached ({hourly_count}), discarding {len(self.pending_alerts)} pending")
            # last_condition already marked during collection, no need to update here
            # DO NOT clear alerted_candles - flags remain to prevent spam
            # Flags will be cleaned up by TTL cleanup (1h) or when new candle starts
            self.pending_alerts = []
            return

        # Save alerts before sending
        alerts_to_send = self.pending_alerts[:]
        self.pending_alerts = []

        # Send FIRST (state updated AFTER success inside send functions)
        if len(alerts_to_send) == 1:
            await self._send_single_alert(alerts_to_send[0])
        else:
            await self._send_mega_alert(alerts_to_send)

    async def _send_single_alert(self, alert: Dict) -> bool:
        """Send single alert. Returns True if successful."""
        try:
            template = alert['template_func'](alert)
        except Exception as e:
            logger.error(f"Template generation failed for {alert['type']} {alert.get('condition')}: {e}")
            # Template failed: keep flags to prevent spam, but don't update last_condition
            # This allows retry if template bug is fixed, but prevents infinite loop
            return False

        success = await send_message_async(template)

        if success:
            # Update state AFTER successful send
            self.throttler.record_alert(alert['condition_key'])
            # last_condition already marked during collection
            logger.info(f"Alert sent: {alert['type']} {alert['condition']}")

            # Export structured JSON signal for Hermes
            export_signal(
                alert_type=alert['type'],
                condition=alert['condition'],
                symbol=alert['symbol'],
                interval=alert['interval'],
                price=alert.get('price'),
                bb_upper=alert.get('bb_upper'),
                bb_lower=alert.get('bb_lower'),
                bb_middle=alert.get('bb_middle'),
                effective_band=alert.get('effective_band'),
                rsi_1M=alert.get('rsi_1M'),
                rsi=alert.get('rsi'),
                prev_high=alert.get('prev_high'),
                prev_low=alert.get('prev_low'),
            )
        else:
            # Send failed: last_condition already marked during collection, activating anti-spam
            # Alert is lost (no automatic retry) - admin should check logs and fix network/Telegram issue
            logger.error(f"Failed to send alert: {alert['type']} {alert['condition']} - alert discarded, anti-spam activated")

        return success

    async def _send_mega_alert(self, alerts: List[Dict]) -> bool:
        """Send consolidated mega-alert. Returns True if successful."""
        message = template_mega_alert(alerts)
        success = await send_message_async(message)

        if success:
            # Update state AFTER successful send
            for alert in alerts:
                self.throttler.record_alert(alert['condition_key'])
                # last_condition already marked during collection
                # Export structured JSON signal for Hermes
                export_signal(
                    alert_type=alert['type'],
                    condition=alert['condition'],
                    symbol=alert['symbol'],
                    interval=alert['interval'],
                    price=alert.get('price'),
                    bb_upper=alert.get('bb_upper'),
                    bb_lower=alert.get('bb_lower'),
                    bb_middle=alert.get('bb_middle'),
                    effective_band=alert.get('effective_band'),
                    rsi_1M=alert.get('rsi_1M'),
                    rsi=alert.get('rsi'),
                    prev_high=alert.get('prev_high'),
                    prev_low=alert.get('prev_low'),
                )
            logger.info(f"Mega-alert sent: {len(alerts)} alerts consolidated")
        else:
            # Send failed: last_condition already marked during collection, activating anti-spam
            # Alerts are lost (no automatic retry) - admin should check logs and fix network/Telegram issue
            logger.error(f"Failed to send mega-alert with {len(alerts)} alerts - alerts discarded, anti-spam activated")

        return success

    async def run(self):
        """Main loop: check candles + consolidation timer"""
        self.running = True
        logger.info("Alert Engine started")

        # Start consolidation timer
        consolidation_task = asyncio.create_task(self._consolidation_timer())
        checked_multi_tf: Set[str] = set()

        try:
            while self.running:
                try:
                    new_candles = await self.check_for_new_candles()

                    if new_candles:
                        for candle in new_candles:
                            await self.process_candle(candle)
                            checked_multi_tf.add(candle["symbol"])

                        # Multi-TF check (copy set to avoid race condition)
                        symbols_to_check = checked_multi_tf.copy()
                        checked_multi_tf.clear()

                        for symbol in symbols_to_check:
                            await self.check_multi_tf_consolidation(symbol)

                    await asyncio.sleep(self.check_interval)

                except Exception as e:
                    logger.exception(f"Error in alert engine loop: {e}")
                    await asyncio.sleep(self.check_interval)

        finally:
            consolidation_task.cancel()
            try:
                await consolidation_task
            except asyncio.CancelledError:
                pass

    async def stop(self):
        """Stop the alert engine gracefully."""
        logger.info("Stopping alert engine...")
        self.running = False

    async def send_daily_summary(self):
        """Delegate daily summary to extracted module."""
        from src.rules.daily_summary import run_daily_summary_loop
        await run_daily_summary_loop(
            rsi_config=self.rsi_config,
            throttler=self.throttler,
            running_flag_fn=lambda: self.running
        )


# Global engine instance
_engine_instance = None


def get_alert_engine() -> AlertEngine:
    """
    Get global alert engine instance (singleton).

    Thread-safety note: this singleton is single-threaded by design.
    The bot runs in a single asyncio event loop, so no lock is needed.
    """
    global _engine_instance
    if _engine_instance is None:
        _engine_instance = AlertEngine()
    return _engine_instance
