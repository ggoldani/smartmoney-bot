"""Tests for BB trend-follow alert integration in AlertEngine.

Trend filter = Dow structure 2-of-3 (1d/1w/1M) since strategy v4; RSI(1M)
is informative context only.
"""
import pytest
from unittest.mock import patch, MagicMock
from src.rules.engine import AlertEngine


@pytest.fixture
def engine():
    """Create AlertEngine with mocked dependencies."""
    # NOTE: DivergenceProcessor is imported deferred inside __init__,
    # so we patch at the source module path.
    with patch("src.rules.engine.get_throttler"), \
         patch("src.rules.engine.get_rsi_config", return_value={"period": 14, "timeframes": ["1d", "1w", "1M"]}), \
         patch("src.rules.engine.get_breakout_config", return_value={"timeframes": ["1d"]}), \
         patch("src.rules.engine.get_alert_config", return_value={}), \
         patch("src.rules.engine.get_bollinger_config", return_value={
             "enabled": True, "timeframe": "1d", "period": 21, "std_mult": 2.0,
             "buffer_pct": 0.5, "trend": {"method": "dow_2of3"}
         }), \
         patch("src.rules.divergence_processor.DivergenceProcessor") as mock_div_proc:
        mock_div_proc.return_value.initialize_state = MagicMock()
        yield AlertEngine()


class TestCollectBBAlert:
    """Tests for _collect_bb_alert() state machine."""

    @patch.object(AlertEngine, "_determine_trend", return_value=("BEAR", {"matrix": {"1d": "DOWN", "1w": "DOWN", "1M": "UP"}, "invalidated": []}))
    @patch("src.rules.engine.analyze_rsi", return_value={"rsi": 40.0})
    @patch("src.rules.engine.check_bb_breach")
    @patch("src.rules.engine.is_price_inside_bands", return_value=False)
    @patch("src.rules.engine.is_indicator_enabled", return_value=True)
    def test_short_alert_on_upper_breach_bear_trend(self, mock_enabled, mock_inside, mock_breach, mock_trend, mock_rsi, engine):
        """Bear structure + upper breach → SHORT alert collected."""
        mock_breach.return_value = {
            "type": "UPPER", "symbol": "BTCUSDT", "interval": "1d",
            "price": 105.0, "bb_upper": 100.0, "bb_middle": 95.0, "effective_band": 100.5
        }
        with patch.object(engine, "_check_throttle_and_mark", return_value=True), \
             patch.object(engine, "_collect_single_alert") as mock_collect:
            engine._collect_bb_alert("BTCUSDT", "1d", 105.0, 1700000000)
            mock_collect.assert_called_once()
            args = mock_collect.call_args
            assert args.kwargs["condition"] == "SHORT"
            assert args.kwargs["alert_type"] == "BB"
            result = args.kwargs["result"]
            assert result["structure_matrix"] == {"1d": "DOWN", "1w": "DOWN", "1M": "UP"}
            assert result["rsi_1M"] == 40.0  # informative context

    @patch.object(AlertEngine, "_determine_trend", return_value=("BULL", {"matrix": {"1d": "UP", "1w": "UP", "1M": "DOWN"}, "invalidated": []}))
    @patch("src.rules.engine.analyze_rsi", return_value={"rsi": 60.0})
    @patch("src.rules.engine.check_bb_breach")
    @patch("src.rules.engine.is_price_inside_bands", return_value=False)
    @patch("src.rules.engine.is_indicator_enabled", return_value=True)
    def test_long_alert_on_lower_breach_bull_trend(self, mock_enabled, mock_inside, mock_breach, mock_trend, mock_rsi, engine):
        mock_breach.return_value = {
            "type": "LOWER", "symbol": "BTCUSDT", "interval": "1d",
            "price": 95.0, "bb_lower": 100.0, "bb_middle": 105.0, "effective_band": 99.5
        }
        with patch.object(engine, "_check_throttle_and_mark", return_value=True), \
             patch.object(engine, "_collect_single_alert") as mock_collect:
            engine._collect_bb_alert("BTCUSDT", "1d", 95.0, 1700000000)
            mock_collect.assert_called_once()
            assert mock_collect.call_args.kwargs["condition"] == "LONG"

    @patch.object(AlertEngine, "_determine_trend", return_value=("BEAR", {"matrix": {"1d": "DOWN", "1w": "DOWN", "1M": "UP"}, "invalidated": []}))
    @patch("src.rules.engine.check_bb_breach")
    @patch("src.rules.engine.is_price_inside_bands", return_value=False)
    @patch("src.rules.engine.is_indicator_enabled", return_value=True)
    def test_no_alert_breach_with_trend_not_against(self, mock_enabled, mock_inside, mock_breach, mock_trend, engine):
        """Bear structure + LOWER breach (with trend) → no alert."""
        mock_breach.return_value = {
            "type": "LOWER", "symbol": "BTCUSDT", "interval": "1d",
            "price": 95.0, "bb_lower": 100.0, "bb_middle": 105.0, "effective_band": 99.5
        }
        with patch.object(engine, "_collect_single_alert") as mock_collect:
            engine._collect_bb_alert("BTCUSDT", "1d", 95.0, 1700000000)
            mock_collect.assert_not_called()

    @patch.object(AlertEngine, "_determine_trend", return_value=(None, {"matrix": {"1d": "UP", "1w": "DOWN", "1M": "NONE"}, "invalidated": []}))
    @patch("src.rules.engine.check_bb_breach")
    @patch("src.rules.engine.is_price_inside_bands", return_value=False)
    @patch("src.rules.engine.is_indicator_enabled", return_value=True)
    def test_no_alert_no_2of3_majority(self, mock_enabled, mock_inside, mock_breach, mock_trend, engine):
        """No strict 2-of-3 majority → no alert on either side."""
        mock_breach.return_value = {"type": "UPPER", "price": 105.0}
        with patch.object(engine, "_collect_single_alert") as mock_collect:
            engine._collect_bb_alert("BTCUSDT", "1d", 105.0, 1700000000)
            mock_collect.assert_not_called()

    @patch("src.rules.engine.check_bb_breach")
    @patch("src.rules.engine.is_price_inside_bands", return_value=True)
    @patch("src.rules.engine.is_indicator_enabled", return_value=True)
    def test_state_reset_when_price_returns_inside(self, mock_enabled, mock_inside, mock_breach, engine):
        """When in breach state and price returns inside bands → state resets to None."""
        engine.last_condition[("BTCUSDT", "1d", "BB")] = "SHORT"
        engine._collect_bb_alert("BTCUSDT", "1d", 100.0, 1700000000)
        assert engine.last_condition[("BTCUSDT", "1d", "BB")] is None
        mock_breach.assert_not_called()  # doesn't even check breach when resetting

    @patch("src.rules.engine.check_bb_breach")
    @patch("src.rules.engine.is_price_inside_bands", return_value=False)
    @patch("src.rules.engine.is_indicator_enabled", return_value=True)
    def test_no_realert_while_still_breaching(self, mock_enabled, mock_inside, mock_breach, engine):
        """When in breach state and still outside bands → no new alert, no check_bb_breach."""
        engine.last_condition[("BTCUSDT", "1d", "BB")] = "SHORT"
        engine._collect_bb_alert("BTCUSDT", "1d", 105.0, 1700000000)
        mock_breach.assert_not_called()  # skipped because still breaching

    @patch("src.rules.engine.is_indicator_enabled", return_value=True)
    def test_disabled_skips(self, mock_enabled, engine):
        """When indicator disabled → no processing."""
        with patch("src.rules.engine.is_indicator_enabled", return_value=False):
            engine._collect_bb_alert("BTCUSDT", "1d", 105.0, 1700000000)
        # No exception, no state change

    @patch("src.rules.engine.is_indicator_enabled", return_value=True)
    def test_wrong_timeframe_skips(self, mock_enabled, engine):
        """BB only on configured timeframe (1d). 4h candle → skip."""
        with patch("src.rules.engine.check_bb_breach") as mock_breach:
            engine._collect_bb_alert("BTCUSDT", "4h", 105.0, 1700000000)
            mock_breach.assert_not_called()


class TestSymbolRouting:
    """Tests for symbol routing via get_symbol_alerts()."""

    @patch("src.rules.engine.get_symbol_alerts", return_value=["bb"])
    @patch("src.rules.engine.is_indicator_enabled", return_value=True)
    def test_rsi_skipped_for_bb_only_symbol(self, mock_enabled, mock_alerts, engine):
        """BB-only symbol should skip RSI alert collection."""
        with patch.object(engine, "_check_throttle_and_mark") as mock_throttle:
            engine._collect_rsi_alert("ETHUSDT", "1d", 1700000000)
            mock_throttle.assert_not_called()

    @patch("src.rules.engine.get_symbol_alerts", return_value=["bb"])
    @patch("src.rules.engine.is_indicator_enabled", return_value=True)
    def test_breakout_skipped_for_bb_only_symbol(self, mock_enabled, mock_alerts, engine):
        with patch.object(engine, "_check_throttle_and_mark") as mock_throttle:
            engine._collect_breakout_alert("ETHUSDT", "1d", 100.0, 1700000000)
            mock_throttle.assert_not_called()

    @patch.object(AlertEngine, "_determine_trend", return_value=("BEAR", {"matrix": {"1d": "DOWN", "1w": "DOWN", "1M": "UP"}, "invalidated": []}))
    @patch("src.rules.engine.get_symbol_alerts", return_value=["rsi", "breakout", "divergence", "bb"])
    @patch("src.rules.engine.is_indicator_enabled", return_value=True)
    def test_bb_runs_for_full_symbol(self, mock_enabled, mock_alerts, mock_trend, engine):
        """Full symbol (all alerts) should proceed to BB check."""
        with patch("src.rules.engine.check_bb_breach", return_value=None) as mock_breach:
            engine._collect_bb_alert("BTCUSDT", "1d", 100.0, 1700000000)
            mock_breach.assert_called_once()


class TestTrendFilterDow2of3:
    """Tests for _determine_trend() using Dow structure 2-of-3 (1d/1w/1M)."""

    @patch("src.rules.engine.fetch_structure_dfs")
    def test_bull_two_up_votes(self, mock_dfs, engine):
        mock_dfs.return_value = {"1d": "df1d", "1w": "df1w", "1M": "df1M"}
        with patch("src.rules.engine.structure_matrix_2of3",
                   return_value=("UP", {"matrix": {"1d": "UP", "1w": "UP", "1M": "DOWN"},
                                        "pivots": {"1d": {}, "1w": {}, "1M": {}}})):
            trend, structure = engine._determine_trend("BTCUSDT")
        assert trend == "BULL"
        assert structure["matrix"] == {"1d": "UP", "1w": "UP", "1M": "DOWN"}
        assert structure["invalidated"] == []
        mock_dfs.assert_called_once_with("BTCUSDT")

    @patch("src.rules.engine.fetch_structure_dfs")
    def test_bear_two_down_votes(self, mock_dfs, engine):
        mock_dfs.return_value = {"1d": "df1d", "1w": "df1w", "1M": "df1M"}
        with patch("src.rules.engine.structure_matrix_2of3",
                   return_value=("DOWN", {"matrix": {"1d": "DOWN", "1w": "DOWN", "1M": "UP"},
                                          "pivots": {"1d": {}, "1w": {}, "1M": {}}})):
            trend, structure = engine._determine_trend("BTCUSDT")
        assert trend == "BEAR"

    @patch("src.rules.engine.fetch_structure_dfs")
    def test_no_majority_none(self, mock_dfs, engine):
        mock_dfs.return_value = {"1d": "df1d", "1w": "df1w", "1M": "df1M"}
        with patch("src.rules.engine.structure_matrix_2of3",
                   return_value=("NONE", {"matrix": {"1d": "UP", "1w": "DOWN", "1M": "RANGE"},
                                          "pivots": {"1d": {}, "1w": {}, "1M": {}}})):
            trend, structure = engine._determine_trend("BTCUSDT")
        assert trend is None
        assert structure["matrix"]["1M"] == "RANGE"

    @patch("src.rules.engine.fetch_structure_dfs")
    def test_insufficient_data_none(self, mock_dfs, engine):
        """Any TF lacking candles → no trend, no crash."""
        mock_dfs.return_value = None
        trend, structure = engine._determine_trend("BTCUSDT")
        assert trend is None
        assert structure is None

    @patch("src.rules.engine.fetch_structure_dfs")
    def test_invalidation_flags_surface(self, mock_dfs, engine):
        """Invalidated TFs appear in structure['invalidated'] for the alert."""
        mock_dfs.return_value = {"1d": "df1d", "1w": "df1w", "1M": "df1M"}
        with patch("src.rules.engine.structure_matrix_2of3",
                   return_value=("DOWN", {"matrix": {"1d": "DOWN", "1w": "DOWN", "1M": "UP"},
                                          "pivots": {"1d": {}, "1w": {},
                                                     "1M": {"invalidated": "LH_BROKEN"}}})):
            trend, structure = engine._determine_trend("BTCUSDT")
        assert trend == "BEAR"
        assert structure["invalidated"] == ["1M"]


class TestBBTemplatesStructure:
    """BB templates render the 2-of-3 matrix + RSI as context."""

    def _short_data(self):
        return {
            "symbol": "BTCUSDT", "interval": "12h", "price": 67500.0,
            "bb_upper": 67000.0, "effective_band": 67335.0, "condition": "SHORT",
            "structure_matrix": {"1d": "DOWN", "1w": "DOWN", "1M": "UP"},
            "structure_invalidated": ["1M"], "rsi_1M": 38.0,
        }

    def _long_data(self):
        return {
            "symbol": "BTCUSDT", "interval": "12h", "price": 94500.0,
            "bb_lower": 95000.0, "effective_band": 94525.0, "condition": "LONG",
            "structure_matrix": {"1d": "UP", "1w": "UP", "1M": "DOWN"},
            "structure_invalidated": [], "rsi_1M": 62.0,
        }

    def test_short_template_shows_matrix_and_rsi(self):
        from src.notif.templates import template_bb_short
        out = template_bb_short(self._short_data())
        assert "2-de-3 baixa" in out
        assert "1M invalidada" in out
        assert "RSI 1M" in out and "38,0" in out

    def test_long_template_shows_matrix(self):
        from src.notif.templates import template_bb_long
        out = template_bb_long(self._long_data())
        assert "2-de-3 alta" in out
        assert "invalidada" not in out
        assert "RSI 1M" in out and "62,0" in out

    def test_real_newlines_not_escaped(self):
        """Regression: patch tool must not escape \\n in f-strings (pitfall)."""
        from src.notif.templates import template_bb_short
        out = template_bb_short(self._short_data())
        assert "\n" in out and "\\n" not in out
