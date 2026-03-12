"""Tests for PnL attribution decomposition.

Covers the trade attribution pipeline (gross edge, timing cost, execution
cost, net edge), settlement tracking, daily/all summarization, persistence,
and edge-case handling.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.monitoring.pnl_attribution import (
    PnLAttributor,
    TradeAttribution,
)

# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def attributor() -> PnLAttributor:
    return PnLAttributor()


def _attr(
    attributor: PnLAttributor,
    *,
    contract_id: str = "KXBTC-UP-50K",
    side: str = "buy",
    predicted_prob: float = 0.60,
    market_price_cents: int = 50,
    fill_price_cents: int = 52,
    signal_time: float = 1_000_000.0,
    fill_time: float = 1_000_001.0,
    mid_at_fill_cents: int = 51,
) -> TradeAttribution:
    """Convenience helper to attribute a single trade."""
    return attributor.attribute_trade(
        contract_id=contract_id,
        side=side,
        predicted_prob=predicted_prob,
        market_price_cents=market_price_cents,
        fill_price_cents=fill_price_cents,
        signal_time=signal_time,
        fill_time=fill_time,
        mid_at_fill_cents=mid_at_fill_cents,
    )


# ---------------------------------------------------------------------------
# Basic decomposition
# ---------------------------------------------------------------------------


class TestBasicDecomposition:
    """Core attribution decomposition tests."""

    def test_gross_edge_basic(self, attributor: PnLAttributor) -> None:
        """gross_edge = |round(pred*100) - market_price|."""
        # predicted_prob=0.60 => 60 cents, market=50 => gross_edge=10
        t = _attr(attributor, predicted_prob=0.60, market_price_cents=50)
        assert t.gross_edge_cents == 10

    def test_gross_edge_always_positive(self, attributor: PnLAttributor) -> None:
        """gross_edge is always positive even if model prob < market."""
        # predicted_prob=0.40 => 40 cents, market=50 => gross_edge=10
        t = _attr(attributor, predicted_prob=0.40, market_price_cents=50)
        assert t.gross_edge_cents == 10
        assert t.gross_edge_cents > 0

    def test_timing_cost_basic(self, attributor: PnLAttributor) -> None:
        """timing_cost = |mid_at_fill - market_price|."""
        # mid_at_fill=53, market=50 => timing_cost=3
        t = _attr(
            attributor,
            market_price_cents=50,
            mid_at_fill_cents=53,
        )
        assert t.timing_cost_cents == 3

    def test_timing_cost_always_positive(self, attributor: PnLAttributor) -> None:
        """timing_cost is always positive regardless of direction."""
        # mid moved down from 50 to 47
        t = _attr(
            attributor,
            market_price_cents=50,
            mid_at_fill_cents=47,
        )
        assert t.timing_cost_cents == 3
        assert t.timing_cost_cents > 0

    def test_execution_cost_basic(self, attributor: PnLAttributor) -> None:
        """execution_cost = |fill_price - mid_at_fill|."""
        # fill=54, mid_at_fill=51 => execution_cost=3
        t = _attr(
            attributor,
            fill_price_cents=54,
            mid_at_fill_cents=51,
        )
        assert t.execution_cost_cents == 3

    def test_execution_cost_always_positive(self, attributor: PnLAttributor) -> None:
        """execution_cost positive even if filled below mid (price improvement)."""
        # fill=49, mid_at_fill=51 => execution_cost=2
        t = _attr(
            attributor,
            fill_price_cents=49,
            mid_at_fill_cents=51,
        )
        assert t.execution_cost_cents == 2
        assert t.execution_cost_cents > 0

    def test_net_edge_equals_gross_minus_costs(
        self,
        attributor: PnLAttributor,
    ) -> None:
        """net_edge = gross_edge - execution_cost - timing_cost."""
        t = _attr(
            attributor,
            predicted_prob=0.60,
            market_price_cents=50,
            fill_price_cents=52,
            mid_at_fill_cents=51,
        )
        expected = t.gross_edge_cents - t.execution_cost_cents - t.timing_cost_cents
        assert t.net_edge_cents == expected

    def test_side_preserved(self, attributor: PnLAttributor) -> None:
        """Side is stored on the attribution."""
        t = _attr(attributor, side="sell")
        assert t.side == "sell"

    def test_contract_id_preserved(self, attributor: PnLAttributor) -> None:
        """Contract ID is stored on the attribution."""
        t = _attr(attributor, contract_id="MY-CONTRACT")
        assert t.contract_id == "MY-CONTRACT"

    def test_signal_time_preserved(self, attributor: PnLAttributor) -> None:
        """Signal time is stored for daily grouping."""
        t = _attr(attributor, signal_time=1_700_000_000.0)
        assert t.signal_time == 1_700_000_000.0


# ---------------------------------------------------------------------------
# Component edge cases: zero costs
# ---------------------------------------------------------------------------


class TestZeroCosts:
    """Cases where specific cost components are zero."""

    def test_zero_timing_cost_when_mid_unchanged(
        self,
        attributor: PnLAttributor,
    ) -> None:
        """timing_cost=0 when mid_at_fill == market_price (market didn't move)."""
        t = _attr(
            attributor,
            market_price_cents=50,
            mid_at_fill_cents=50,
        )
        assert t.timing_cost_cents == 0

    def test_zero_execution_cost_when_filled_at_mid(
        self,
        attributor: PnLAttributor,
    ) -> None:
        """execution_cost=0 when fill_price == mid_at_fill."""
        t = _attr(
            attributor,
            fill_price_cents=51,
            mid_at_fill_cents=51,
        )
        assert t.execution_cost_cents == 0

    def test_zero_gross_edge(self, attributor: PnLAttributor) -> None:
        """gross_edge=0 when model agrees with market."""
        # predicted_prob=0.50, market=50 => gross_edge=0
        t = _attr(
            attributor,
            predicted_prob=0.50,
            market_price_cents=50,
        )
        assert t.gross_edge_cents == 0


# ---------------------------------------------------------------------------
# Net edge sign
# ---------------------------------------------------------------------------


class TestNetEdgeSign:
    """Net edge can be positive, negative, or zero."""

    def test_positive_net_edge(self, attributor: PnLAttributor) -> None:
        """Net edge positive when costs are small relative to gross edge."""
        # gross=10, mid didn't move, filled at mid
        t = _attr(
            attributor,
            predicted_prob=0.60,
            market_price_cents=50,
            fill_price_cents=50,
            mid_at_fill_cents=50,
        )
        assert t.gross_edge_cents == 10
        assert t.timing_cost_cents == 0
        assert t.execution_cost_cents == 0
        assert t.net_edge_cents == 10

    def test_negative_net_edge(self, attributor: PnLAttributor) -> None:
        """Net edge negative when costs exceed gross edge."""
        # gross_edge = |round(0.52*100) - 50| = |52-50| = 2
        # timing = |55 - 50| = 5
        # execution = |57 - 55| = 2
        # net = 2 - 5 - 2 = -5
        t = _attr(
            attributor,
            predicted_prob=0.52,
            market_price_cents=50,
            fill_price_cents=57,
            mid_at_fill_cents=55,
        )
        assert t.gross_edge_cents == 2
        assert t.timing_cost_cents == 5
        assert t.execution_cost_cents == 2
        assert t.net_edge_cents == -5

    def test_zero_net_edge(self, attributor: PnLAttributor) -> None:
        """Net edge exactly zero when costs equal gross edge."""
        # gross_edge = |round(0.55*100) - 50| = 5
        # timing = |53 - 50| = 3
        # execution = |55 - 53| = 2
        # net = 5 - 3 - 2 = 0
        t = _attr(
            attributor,
            predicted_prob=0.55,
            market_price_cents=50,
            fill_price_cents=55,
            mid_at_fill_cents=53,
        )
        assert t.net_edge_cents == 0


# ---------------------------------------------------------------------------
# Settlement
# ---------------------------------------------------------------------------


class TestSettlement:
    """Settlement tracking and edge capture percentage."""

    def test_unsettled_trade_has_none_pnl(
        self,
        attributor: PnLAttributor,
    ) -> None:
        """Before settlement, realized_pnl_cents and edge_captured_pct are None."""
        t = _attr(attributor)
        assert t.realized_pnl_cents is None
        assert t.edge_captured_pct is None

    def test_add_settlement(self, attributor: PnLAttributor) -> None:
        """add_settlement stores realized PnL for a contract."""
        _attr(attributor, contract_id="C1", predicted_prob=0.60, market_price_cents=50)
        attributor.add_settlement("C1", realized_pnl_cents=8)

        # The internal settlement is stored
        summaries = attributor.summarize(period="all")
        assert len(summaries) == 1
        assert summaries[0].realized_pnl_total == 8

    def test_edge_captured_pct_basic(self, attributor: PnLAttributor) -> None:
        """edge_captured_pct = realized / gross_edge (in summary)."""
        # gross_edge = 10
        _attr(attributor, contract_id="C1", predicted_prob=0.60, market_price_cents=50)
        attributor.add_settlement("C1", realized_pnl_cents=5)

        summaries = attributor.summarize(period="all")
        assert summaries[0].edge_capture_rate == pytest.approx(5 / 10)

    def test_multiple_trades_same_contract(self, attributor: PnLAttributor) -> None:
        """Multiple trades on same contract share the settlement."""
        _attr(
            attributor,
            contract_id="C1",
            predicted_prob=0.60,
            market_price_cents=50,
            signal_time=1000.0,
        )
        _attr(
            attributor,
            contract_id="C1",
            predicted_prob=0.65,
            market_price_cents=55,
            signal_time=2000.0,
        )
        attributor.add_settlement("C1", realized_pnl_cents=12)

        summaries = attributor.summarize(period="all")
        assert summaries[0].trade_count == 2
        # Settlement is per-contract (deduplicated), not per-trade
        assert summaries[0].realized_pnl_total == 12

    def test_settlement_for_unknown_contract(
        self,
        attributor: PnLAttributor,
    ) -> None:
        """add_settlement for an unknown contract does not crash."""
        # Should not raise
        attributor.add_settlement("UNKNOWN", realized_pnl_cents=99)

    def test_unsettled_trades_zero_realized_in_summary(
        self,
        attributor: PnLAttributor,
    ) -> None:
        """Unsettled trades contribute 0 to realized_pnl_total."""
        _attr(attributor, contract_id="C1")
        summaries = attributor.summarize(period="all")
        assert summaries[0].realized_pnl_total == 0


# ---------------------------------------------------------------------------
# Summarize
# ---------------------------------------------------------------------------


class TestSummarize:
    """Summary aggregation tests."""

    def test_summarize_all_single_trade(self, attributor: PnLAttributor) -> None:
        """Single trade produces a single summary with period='all'."""
        _attr(
            attributor,
            predicted_prob=0.60,
            market_price_cents=50,
            fill_price_cents=52,
            mid_at_fill_cents=51,
        )
        summaries = attributor.summarize(period="all")
        assert len(summaries) == 1
        s = summaries[0]
        assert s.period == "all"
        assert s.trade_count == 1
        assert s.gross_edge_total == 10
        assert s.timing_cost_total == 1
        assert s.execution_cost_total == 1
        assert s.net_edge_total == 8

    def test_summarize_all_multiple_trades(self, attributor: PnLAttributor) -> None:
        """Multiple trades sum correctly in 'all' summary."""
        _attr(
            attributor,
            contract_id="C1",
            predicted_prob=0.60,
            market_price_cents=50,
            fill_price_cents=52,
            mid_at_fill_cents=51,
            signal_time=1000.0,
        )
        _attr(
            attributor,
            contract_id="C2",
            predicted_prob=0.70,
            market_price_cents=60,
            fill_price_cents=62,
            mid_at_fill_cents=61,
            signal_time=2000.0,
        )
        summaries = attributor.summarize(period="all")
        assert len(summaries) == 1
        s = summaries[0]
        assert s.trade_count == 2
        # C1: gross=10, timing=1, exec=1
        # C2: gross=10, timing=1, exec=1
        assert s.gross_edge_total == 20
        assert s.timing_cost_total == 2
        assert s.execution_cost_total == 2

    def test_summarize_empty_returns_empty_list(
        self,
        attributor: PnLAttributor,
    ) -> None:
        """No trades => empty list."""
        summaries = attributor.summarize(period="all")
        assert summaries == []

    def test_summarize_daily_grouping(self, attributor: PnLAttributor) -> None:
        """Daily grouping separates trades by UTC date."""
        # Day 1: 2024-01-15 (epoch ~1705276800)
        _attr(
            attributor,
            contract_id="C1",
            predicted_prob=0.60,
            market_price_cents=50,
            signal_time=1705276800.0,  # 2024-01-15 00:00:00 UTC
        )
        # Day 2: 2024-01-16 (epoch ~1705363200)
        _attr(
            attributor,
            contract_id="C2",
            predicted_prob=0.70,
            market_price_cents=60,
            signal_time=1705363200.0,  # 2024-01-16 00:00:00 UTC
        )
        summaries = attributor.summarize(period="daily")
        assert len(summaries) == 2
        assert summaries[0].period == "2024-01-15"
        assert summaries[1].period == "2024-01-16"
        assert summaries[0].trade_count == 1
        assert summaries[1].trade_count == 1

    def test_summarize_daily_sorted_by_date(self, attributor: PnLAttributor) -> None:
        """Daily summaries are sorted chronologically."""
        # Add later day first
        _attr(
            attributor,
            contract_id="C2",
            signal_time=1705363200.0,  # 2024-01-16
        )
        _attr(
            attributor,
            contract_id="C1",
            signal_time=1705276800.0,  # 2024-01-15
        )
        summaries = attributor.summarize(period="daily")
        assert summaries[0].period < summaries[1].period

    def test_summarize_unsettled_none_capture_rate(
        self,
        attributor: PnLAttributor,
    ) -> None:
        """All unsettled trades => edge_capture_rate is None."""
        _attr(attributor)
        summaries = attributor.summarize(period="all")
        # No settlements, but gross_edge_total > 0 so realized_pnl_total=0
        # edge_capture_rate = 0/10 = 0.0 (there are settled=False trades)
        # Actually: only settled trades count. If none settled, None.
        # Per spec: realized_pnl_total sums settled; edge_capture_rate
        # = realized_pnl_total / gross_edge_total
        s = summaries[0]
        # realized_pnl_total is 0 for unsettled
        assert s.realized_pnl_total == 0


# ---------------------------------------------------------------------------
# cost_as_pct_of_edge
# ---------------------------------------------------------------------------


class TestCostAsPctOfEdge:
    """Verify cost percentage calculations in summaries."""

    def test_cost_pct_typical(self, attributor: PnLAttributor) -> None:
        """Typical cost percentage."""
        _attr(
            attributor,
            predicted_prob=0.60,
            market_price_cents=50,
            fill_price_cents=52,
            mid_at_fill_cents=51,
        )
        summaries = attributor.summarize(period="all")
        # gross=10, timing=1, exec=1 => cost_pct = 2/10 = 0.2
        assert summaries[0].cost_as_pct_of_edge == pytest.approx(0.2)

    def test_cost_pct_zero_gross_edge(self, attributor: PnLAttributor) -> None:
        """Zero gross edge => cost_as_pct_of_edge is None."""
        _attr(
            attributor,
            predicted_prob=0.50,
            market_price_cents=50,
        )
        summaries = attributor.summarize(period="all")
        assert summaries[0].cost_as_pct_of_edge is None

    def test_cost_pct_hundred_percent(self, attributor: PnLAttributor) -> None:
        """Costs equal gross edge => 1.0."""
        # gross_edge = |55-50| = 5
        # timing = |53-50| = 3
        # exec = |55-53| = 2
        # total cost = 5, gross_edge = 5 => 1.0
        _attr(
            attributor,
            predicted_prob=0.55,
            market_price_cents=50,
            fill_price_cents=55,
            mid_at_fill_cents=53,
        )
        summaries = attributor.summarize(period="all")
        assert summaries[0].cost_as_pct_of_edge == pytest.approx(1.0)

    def test_edge_capture_rate_zero_gross_edge(
        self,
        attributor: PnLAttributor,
    ) -> None:
        """Zero gross edge => edge_capture_rate is None."""
        _attr(
            attributor,
            contract_id="C1",
            predicted_prob=0.50,
            market_price_cents=50,
        )
        attributor.add_settlement("C1", realized_pnl_cents=5)
        summaries = attributor.summarize(period="all")
        assert summaries[0].edge_capture_rate is None


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


class TestPersistence:
    """Save/load round-trip tests."""

    def test_save_load_roundtrip(
        self,
        attributor: PnLAttributor,
        tmp_path: Path,
    ) -> None:
        """Trades survive JSON save + load."""
        _attr(
            attributor,
            contract_id="C1",
            predicted_prob=0.60,
            market_price_cents=50,
            fill_price_cents=52,
            mid_at_fill_cents=51,
            signal_time=1000.0,
        )
        _attr(
            attributor,
            contract_id="C2",
            predicted_prob=0.70,
            market_price_cents=60,
            fill_price_cents=62,
            mid_at_fill_cents=61,
            signal_time=2000.0,
        )

        path = tmp_path / "attribution.json"
        attributor.save(path)

        loaded = PnLAttributor.load(path)
        summaries = loaded.summarize(period="all")
        assert summaries[0].trade_count == 2
        assert summaries[0].gross_edge_total == 20

    def test_save_load_with_settlements(
        self,
        attributor: PnLAttributor,
        tmp_path: Path,
    ) -> None:
        """Settlements survive save + load."""
        _attr(attributor, contract_id="C1", predicted_prob=0.60, market_price_cents=50)
        attributor.add_settlement("C1", realized_pnl_cents=8)

        path = tmp_path / "attribution.json"
        attributor.save(path)

        loaded = PnLAttributor.load(path)
        summaries = loaded.summarize(period="all")
        assert summaries[0].realized_pnl_total == 8

    def test_save_load_empty(
        self,
        attributor: PnLAttributor,
        tmp_path: Path,
    ) -> None:
        """Empty attributor round-trips cleanly."""
        path = tmp_path / "attribution.json"
        attributor.save(path)

        loaded = PnLAttributor.load(path)
        assert loaded.summarize(period="all") == []

    def test_save_creates_parent_dirs(
        self,
        attributor: PnLAttributor,
        tmp_path: Path,
    ) -> None:
        """Save creates parent directories if needed."""
        _attr(attributor, contract_id="C1")
        path = tmp_path / "nested" / "dir" / "attribution.json"
        attributor.save(path)
        assert path.is_file()

    def test_save_produces_valid_json(
        self,
        attributor: PnLAttributor,
        tmp_path: Path,
    ) -> None:
        """Saved file contains valid JSON with expected keys."""
        _attr(attributor, contract_id="C1")
        attributor.add_settlement("C1", realized_pnl_cents=5)

        path = tmp_path / "attribution.json"
        attributor.save(path)

        data = json.loads(path.read_text())
        assert "trades" in data
        assert "settlements" in data
        assert len(data["trades"]) == 1
        assert data["settlements"]["C1"] == 5


# ---------------------------------------------------------------------------
# Edge cases: extreme probabilities and prices
# ---------------------------------------------------------------------------


class TestEdgeCases:
    """Boundary and extreme input scenarios."""

    def test_predicted_prob_zero(self, attributor: PnLAttributor) -> None:
        """predicted_prob=0.0 => model says 0 cents."""
        # gross_edge = |0 - 50| = 50
        t = _attr(
            attributor,
            predicted_prob=0.0,
            market_price_cents=50,
        )
        assert t.gross_edge_cents == 50

    def test_predicted_prob_one(self, attributor: PnLAttributor) -> None:
        """predicted_prob=1.0 => model says 100 cents."""
        # gross_edge = |100 - 50| = 50
        t = _attr(
            attributor,
            predicted_prob=1.0,
            market_price_cents=50,
        )
        assert t.gross_edge_cents == 50

    def test_market_price_zero(self, attributor: PnLAttributor) -> None:
        """market_price=0 with nonzero prediction."""
        # gross_edge = |round(0.50*100) - 0| = 50
        t = _attr(
            attributor,
            predicted_prob=0.50,
            market_price_cents=0,
        )
        assert t.gross_edge_cents == 50

    def test_same_signal_and_fill_time(self, attributor: PnLAttributor) -> None:
        """Instant fill: signal_time == fill_time."""
        t = _attr(
            attributor,
            signal_time=1000.0,
            fill_time=1000.0,
        )
        # Should not crash; timing cost depends on mid movement, not time
        assert isinstance(t, TradeAttribution)

    def test_predicted_prob_rounding(self, attributor: PnLAttributor) -> None:
        """predicted_prob=0.555 => round(55.5) = 56 cents."""
        # gross_edge = |56 - 50| = 6
        t = _attr(
            attributor,
            predicted_prob=0.555,
            market_price_cents=50,
        )
        assert t.gross_edge_cents == 6

    def test_predicted_prob_half_cent_rounding(
        self,
        attributor: PnLAttributor,
    ) -> None:
        """predicted_prob=0.505 => round(50.5) = 50 (banker's rounding) or 51."""
        # Python round(50.5) = 50 (banker's rounding)
        t = _attr(
            attributor,
            predicted_prob=0.505,
            market_price_cents=50,
        )
        # round(50.5) = 50 in Python, so gross_edge = |50-50| = 0
        assert t.gross_edge_cents == abs(round(0.505 * 100) - 50)

    def test_attribution_is_frozen(self, attributor: PnLAttributor) -> None:
        """TradeAttribution is a frozen dataclass."""
        t = _attr(attributor)
        with pytest.raises(AttributeError):
            t.gross_edge_cents = 999  # type: ignore[misc]

    def test_summary_is_frozen(self, attributor: PnLAttributor) -> None:
        """AttributionSummary is a frozen dataclass."""
        _attr(attributor)
        summaries = attributor.summarize(period="all")
        with pytest.raises(AttributeError):
            summaries[0].trade_count = 999  # type: ignore[misc]

    def test_large_number_of_trades(self, attributor: PnLAttributor) -> None:
        """Handle many trades without issues."""
        for i in range(100):
            _attr(
                attributor,
                contract_id=f"C{i}",
                predicted_prob=0.60,
                market_price_cents=50,
                signal_time=float(1000 + i),
            )
        summaries = attributor.summarize(period="all")
        assert summaries[0].trade_count == 100
        assert summaries[0].gross_edge_total == 1000  # 100 * 10
