"""Tests for LP microstructure analyzer."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.execution.lp_microstructure import (
    LPAnalysis,
    LPMicroConfig,
    LPMicrostructureAnalyzer,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_trade(
    price: int,
    midpoint: int,
    side: int,
    quantity: int = 1,
    future_midpoint: int | None = None,
) -> dict:
    """Helper to build a trade dict."""
    return {
        "price": price,
        "midpoint": midpoint,
        "side": side,
        "quantity": quantity,
        "future_midpoint": future_midpoint if future_midpoint is not None else midpoint,
    }


@pytest.fixture()
def symmetric_trades() -> list[dict]:
    """50 buys above midpoint + 50 sells below midpoint.

    Prices are 2 cents away from midpoint=50, future midpoint stays at 50
    (no adverse selection).
    """
    trades = []
    for _ in range(50):
        trades.append(_make_trade(price=52, midpoint=50, side=1, future_midpoint=50))
        trades.append(_make_trade(price=48, midpoint=50, side=-1, future_midpoint=50))
    return trades


@pytest.fixture()
def informed_trades() -> list[dict]:
    """Trades where informed flow moves the midpoint.

    Buys at 52 with midpoint 50, future midpoint moves to 54 (buyer was right).
    Sells at 48 with midpoint 50, future midpoint moves to 46 (seller was right).
    """
    trades = []
    for _ in range(50):
        trades.append(_make_trade(price=52, midpoint=50, side=1, future_midpoint=54))
        trades.append(_make_trade(price=48, midpoint=50, side=-1, future_midpoint=46))
    return trades


@pytest.fixture()
def default_analyzer() -> LPMicrostructureAnalyzer:
    return LPMicrostructureAnalyzer()


@pytest.fixture()
def small_analyzer() -> LPMicrostructureAnalyzer:
    return LPMicrostructureAnalyzer(LPMicroConfig(window_size=50, min_observations=5))


# ---------------------------------------------------------------------------
# Config defaults
# ---------------------------------------------------------------------------


class TestConfig:
    """LPMicroConfig default values."""

    def test_default_window_size(self) -> None:
        cfg = LPMicroConfig()
        assert cfg.window_size == 100

    def test_default_min_observations(self) -> None:
        cfg = LPMicroConfig()
        assert cfg.min_observations == 30

    def test_default_adverse_selection_method(self) -> None:
        cfg = LPMicroConfig()
        assert cfg.adverse_selection_method == "trade_direction"

    def test_default_inventory_decay(self) -> None:
        cfg = LPMicroConfig()
        assert cfg.inventory_decay == 0.95

    def test_frozen(self) -> None:
        cfg = LPMicroConfig()
        with pytest.raises(AttributeError):
            cfg.window_size = 200  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Effective spread
# ---------------------------------------------------------------------------


class TestEffectiveSpread:
    """Effective spread = 2 * mean(side * (price - midpoint)) in bps."""

    def test_symmetric_buys_and_sells(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """Buys at 52, sells at 48, midpoint 50 => eff spread = 2*2/50*10000 = 800 bps."""
        prices = np.array([52, 48, 52, 48], dtype=np.float64)
        midpoints = np.array([50, 50, 50, 50], dtype=np.float64)
        sides = np.array([1, -1, 1, -1], dtype=np.float64)
        result = small_analyzer.effective_spread(prices, midpoints, sides)
        # side*(price-mid): 1*(52-50)=2, -1*(48-50)=2, etc. => mean=2 => 2*2=4 cents
        # 4/50*10000 = 800 bps
        assert result == pytest.approx(800.0)

    def test_zero_spread(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """Price equals midpoint => zero effective spread."""
        prices = np.array([50, 50, 50], dtype=np.float64)
        midpoints = np.array([50, 50, 50], dtype=np.float64)
        sides = np.array([1, -1, 1], dtype=np.float64)
        result = small_analyzer.effective_spread(prices, midpoints, sides)
        assert result == pytest.approx(0.0)

    def test_asymmetric_spread(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """Buys at 53, sells at 49, midpoint 50 => different spreads."""
        prices = np.array([53, 49], dtype=np.float64)
        midpoints = np.array([50, 50], dtype=np.float64)
        sides = np.array([1, -1], dtype=np.float64)
        # side*(price-mid): 1*3=3, -1*(-1)=1 => mean=2 => 2*2=4 => 4/50*10000=800
        result = small_analyzer.effective_spread(prices, midpoints, sides)
        assert result == pytest.approx(800.0)


# ---------------------------------------------------------------------------
# Realized spread
# ---------------------------------------------------------------------------


class TestRealizedSpread:
    """Realized spread = 2 * mean(side * (price - future_midpoint)) in bps."""

    def test_no_price_movement(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """Future midpoint = current midpoint => realized = effective."""
        prices = np.array([52, 48], dtype=np.float64)
        midpoints = np.array([50, 50], dtype=np.float64)
        sides = np.array([1, -1], dtype=np.float64)
        future_mids = np.array([50, 50], dtype=np.float64)
        result = small_analyzer.realized_spread(prices, midpoints, sides, future_mids)
        assert result == pytest.approx(800.0)

    def test_adverse_movement(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """Future midpoint moves against LP => realized < effective."""
        prices = np.array([52, 48], dtype=np.float64)
        midpoints = np.array([50, 50], dtype=np.float64)
        sides = np.array([1, -1], dtype=np.float64)
        # Buy at 52, future mid goes to 54 => LP lost 2 cents
        # Sell at 48, future mid goes to 46 => LP lost 2 cents
        future_mids = np.array([54, 46], dtype=np.float64)
        result = small_analyzer.realized_spread(prices, midpoints, sides, future_mids)
        # side*(price-future): 1*(52-54)=-2, -1*(48-46)=-2 => mean=-2 => 2*(-2)=-4
        # -4/50*10000 = -800 bps
        assert result == pytest.approx(-800.0)


# ---------------------------------------------------------------------------
# Adverse selection decomposition
# ---------------------------------------------------------------------------


class TestAdverseSelection:
    """AS = effective - realized. Positive means informed flow."""

    def test_positive_when_informed(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """effective > realized => positive AS."""
        result = small_analyzer.adverse_selection_component(800.0, 200.0)
        assert result == pytest.approx(600.0)

    def test_zero_when_no_information(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """effective == realized => zero AS."""
        result = small_analyzer.adverse_selection_component(800.0, 800.0)
        assert result == pytest.approx(0.0)

    def test_negative_when_lp_profits(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """effective < realized => negative AS (LP captures more than charged)."""
        result = small_analyzer.adverse_selection_component(200.0, 500.0)
        assert result == pytest.approx(-300.0)


# ---------------------------------------------------------------------------
# Inventory risk
# ---------------------------------------------------------------------------


class TestInventoryRisk:
    """Exponentially-weighted std of cumulative positions."""

    def test_constant_position(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """No variation in position => zero risk."""
        positions = np.array([10.0, 10.0, 10.0, 10.0, 10.0])
        result = small_analyzer.inventory_risk(positions)
        assert result == pytest.approx(0.0)

    def test_trending_position(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """Monotonically increasing position => nonzero risk."""
        positions = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0])
        result = small_analyzer.inventory_risk(positions)
        assert result > 0.0

    def test_mean_reverting_lower_risk(
        self, small_analyzer: LPMicrostructureAnalyzer
    ) -> None:
        """Mean-reverting positions have lower risk than trending."""
        trending = np.arange(1.0, 21.0)
        mean_reverting = np.array([1.0, -1.0] * 10, dtype=np.float64)
        risk_trending = small_analyzer.inventory_risk(trending)
        risk_mean_rev = small_analyzer.inventory_risk(mean_reverting)
        assert risk_trending > risk_mean_rev

    def test_single_position(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """Single observation => zero risk."""
        positions = np.array([5.0])
        result = small_analyzer.inventory_risk(positions)
        assert result == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# LP profitability
# ---------------------------------------------------------------------------


class TestLPProfitability:
    """LP PnL = mean(side * (future_midpoint - price))."""

    def test_profitable_lp(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """LP buys low, future mid stays => negative PnL (LP profit convention)."""
        trades = [
            _make_trade(price=52, midpoint=50, side=1, future_midpoint=50),
            _make_trade(price=48, midpoint=50, side=-1, future_midpoint=50),
        ]
        # side*(future-price): 1*(50-52)=-2, -1*(50-48)=-2 => mean=-2
        result = small_analyzer.lp_profitability(trades)
        assert result == pytest.approx(-2.0)

    def test_unprofitable_lp(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """Informed flow moves midpoint => positive PnL (LP loss)."""
        trades = [
            _make_trade(price=52, midpoint=50, side=1, future_midpoint=56),
            _make_trade(price=48, midpoint=50, side=-1, future_midpoint=44),
        ]
        # side*(future-price): 1*(56-52)=4, -1*(44-48)=4 => mean=4
        result = small_analyzer.lp_profitability(trades)
        assert result == pytest.approx(4.0)

    def test_breakeven(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """Price equals future midpoint => zero PnL."""
        trades = [
            _make_trade(price=50, midpoint=50, side=1, future_midpoint=50),
            _make_trade(price=50, midpoint=50, side=-1, future_midpoint=50),
        ]
        result = small_analyzer.lp_profitability(trades)
        assert result == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Information share
# ---------------------------------------------------------------------------


class TestInformationShare:
    """R-squared of midpoint changes regressed on trade direction."""

    def test_high_information_share(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """Trades perfectly predict midpoint direction => R^2 near 1."""
        # Buy => midpoint goes up, sell => midpoint goes down
        midpoint_changes = np.array([2, -2, 2, -2, 2, -2, 2, -2, 2, -2], dtype=np.float64)
        trade_dirs = np.array([1, -1, 1, -1, 1, -1, 1, -1, 1, -1], dtype=np.float64)
        result = small_analyzer.information_share(midpoint_changes, trade_dirs)
        assert result == pytest.approx(1.0)

    def test_zero_information_share(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """No relationship between trades and midpoint moves => R^2 ~ 0."""
        rng = np.random.default_rng(42)
        midpoint_changes = rng.standard_normal(500)
        trade_dirs = rng.choice([-1, 1], size=500).astype(np.float64)
        result = small_analyzer.information_share(midpoint_changes, trade_dirs)
        assert result < 0.05

    def test_range_zero_to_one(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """Information share is bounded [0, 1]."""
        rng = np.random.default_rng(99)
        midpoint_changes = rng.standard_normal(100) + rng.choice([-1, 1], size=100) * 0.5
        trade_dirs = rng.choice([-1, 1], size=100).astype(np.float64)
        result = small_analyzer.information_share(midpoint_changes, trade_dirs)
        assert 0.0 <= result <= 1.0

    def test_zero_midpoint_changes(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """No midpoint movement => information share = 0."""
        midpoint_changes = np.zeros(10)
        trade_dirs = np.array([1, -1, 1, -1, 1, -1, 1, -1, 1, -1], dtype=np.float64)
        result = small_analyzer.information_share(midpoint_changes, trade_dirs)
        assert result == pytest.approx(0.0)

    def test_insufficient_data(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """Single observation => 0."""
        result = small_analyzer.information_share(np.array([1.0]), np.array([1.0]))
        assert result == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Full analyze() pipeline
# ---------------------------------------------------------------------------


class TestAnalyzePipeline:
    """End-to-end analyze() orchestration."""

    def test_full_analysis(
        self, small_analyzer: LPMicrostructureAnalyzer, symmetric_trades: list[dict]
    ) -> None:
        """Full pipeline returns all fields populated."""
        result = small_analyzer.analyze(symmetric_trades)
        assert isinstance(result, LPAnalysis)
        assert result.n_trades == 50  # window_size=50 caps 100 trades
        assert result.effective_spread_bps != 0.0
        assert isinstance(result.inventory_risk, float)
        assert isinstance(result.information_share, float)

    def test_informed_flow_detected(
        self, small_analyzer: LPMicrostructureAnalyzer, informed_trades: list[dict]
    ) -> None:
        """Informed trades produce positive adverse selection."""
        result = small_analyzer.analyze(informed_trades)
        assert result.adverse_selection_bps > 0.0

    def test_uninformed_flow(
        self, small_analyzer: LPMicrostructureAnalyzer, symmetric_trades: list[dict]
    ) -> None:
        """Uninformed trades (no future midpoint movement) => zero AS."""
        result = small_analyzer.analyze(symmetric_trades)
        assert result.adverse_selection_bps == pytest.approx(0.0)

    def test_lp_pnl_sign_with_symmetric(
        self, small_analyzer: LPMicrostructureAnalyzer, symmetric_trades: list[dict]
    ) -> None:
        """Symmetric trades with no midpoint movement => LP profit (negative PnL)."""
        result = small_analyzer.analyze(symmetric_trades)
        assert result.lp_pnl_per_trade < 0.0  # LP is profitable

    def test_window_caps_trades(self) -> None:
        """When trades exceed window_size, only recent trades used."""
        analyzer = LPMicrostructureAnalyzer(
            LPMicroConfig(window_size=10, min_observations=5)
        )
        trades = [
            _make_trade(price=52, midpoint=50, side=1, future_midpoint=50)
            for _ in range(20)
        ]
        result = analyzer.analyze(trades)
        assert result.n_trades == 10


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    """Edge cases and error handling."""

    def test_insufficient_data_raises(
        self, default_analyzer: LPMicrostructureAnalyzer
    ) -> None:
        """ValueError when trades < min_observations."""
        trades = [_make_trade(price=50, midpoint=50, side=1) for _ in range(5)]
        with pytest.raises(ValueError, match="Need at least 30"):
            default_analyzer.analyze(trades)

    def test_all_buys(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """All buy-side trades still produce valid analysis."""
        trades = [
            _make_trade(price=52, midpoint=50, side=1, future_midpoint=50)
            for _ in range(10)
        ]
        result = small_analyzer.analyze(trades)
        assert result.n_trades == 10
        assert result.effective_spread_bps > 0.0

    def test_all_sells(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """All sell-side trades still produce valid analysis."""
        trades = [
            _make_trade(price=48, midpoint=50, side=-1, future_midpoint=50)
            for _ in range(10)
        ]
        result = small_analyzer.analyze(trades)
        assert result.n_trades == 10
        assert result.effective_spread_bps > 0.0

    def test_single_side_information_share(
        self, small_analyzer: LPMicrostructureAnalyzer
    ) -> None:
        """All same direction => trade_dirs has zero variance => info share 0."""
        trade_dirs = np.ones(10)
        midpoint_changes = np.array([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], dtype=np.float64)
        result = small_analyzer.information_share(midpoint_changes, trade_dirs)
        assert result == pytest.approx(0.0)

    def test_exact_min_observations(self) -> None:
        """Exactly min_observations trades should work."""
        analyzer = LPMicrostructureAnalyzer(
            LPMicroConfig(window_size=100, min_observations=5)
        )
        trades = [
            _make_trade(price=52, midpoint=50, side=1, future_midpoint=50)
            for _ in range(5)
        ]
        result = analyzer.analyze(trades)
        assert result.n_trades == 5

    def test_varying_quantities(self, small_analyzer: LPMicrostructureAnalyzer) -> None:
        """Different quantities affect inventory risk."""
        trades_small = [
            _make_trade(price=52, midpoint=50, side=1, quantity=1, future_midpoint=50)
            for _ in range(10)
        ]
        trades_large = [
            _make_trade(price=52, midpoint=50, side=1, quantity=100, future_midpoint=50)
            for _ in range(10)
        ]
        result_small = small_analyzer.analyze(trades_small)
        result_large = small_analyzer.analyze(trades_large)
        # Larger quantities should produce higher inventory risk
        assert result_large.inventory_risk > result_small.inventory_risk
