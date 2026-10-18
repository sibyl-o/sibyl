"""Tests for EconomicsBacktester."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.domains.economics.backtest import (
    EconomicsBacktester,
    EconomicsBacktestEvent,
)
from sibyl.domains.economics.model import EconomicsPredictionModel


@pytest.fixture
def model() -> EconomicsPredictionModel:
    return EconomicsPredictionModel()


@pytest.fixture
def backtester(model: EconomicsPredictionModel) -> EconomicsBacktester:
    return EconomicsBacktester(model=model, min_edge_cents=0.0)


def _make_event(
    # GDP, venue-shaped: KXFEDDECISION and KXCPI get no prediction (#2593, #2594).
    ticker: str = "KXGDP-26OCT30-T2.0",
    outcome: int = 1,
    mid: int = 50,
    desc: str = "test",
) -> EconomicsBacktestEvent:
    return EconomicsBacktestEvent(
        contract_id=ticker,
        outcome=outcome,
        event_date=datetime(2025, 3, 19, tzinfo=UTC),
        market_mid_cents=mid,
        description=desc,
    )


class TestBacktesterRun:
    def test_single_event(self, backtester: EconomicsBacktester) -> None:
        events = [_make_event()]
        result = backtester.run(events)
        assert result.n_events == 1
        assert len(result.trades) == 1

    def test_empty_events(self, backtester: EconomicsBacktester) -> None:
        result = backtester.run([])
        assert result.n_events == 0
        assert result.accuracy == 0.0
        assert result.brier_score == 0.0

    def test_accuracy_computed(self, backtester: EconomicsBacktester) -> None:
        events = [
            _make_event("KXGDP-26OCT30-T2.0", outcome=1),
            _make_event("KXGDP-26JUL30-T1.5", outcome=0),
        ]
        result = backtester.run(events)
        assert result.n_events == 2
        assert 0.0 <= result.accuracy <= 1.0

    def test_brier_score_range(self, backtester: EconomicsBacktester) -> None:
        events = [_make_event()]
        result = backtester.run(events)
        assert 0.0 <= result.brier_score <= 1.0

    def test_log_loss_positive(self, backtester: EconomicsBacktester) -> None:
        events = [_make_event()]
        result = backtester.run(events)
        assert result.log_loss >= 0.0

    def test_by_indicator_breakdown(self, backtester: EconomicsBacktester) -> None:
        events = [
            _make_event("KXGDP-26OCT30-T2.0", outcome=1),
            _make_event("KXPAYROLLS-26OCT-T50000", outcome=0),
            # Refused contracts take no trade, so they never reach the breakdown.
            _make_event("KXFEDDECISION-26DEC-H25", outcome=1),
            _make_event("KXCPI-26OCT-T0.2", outcome=0),
        ]
        result = backtester.run(events)
        assert "GDP" in result.by_indicator
        assert "PAYROLLS" in result.by_indicator
        assert "FED_DECISION" not in result.by_indicator
        assert "CPI" not in result.by_indicator


class TestPnLSimulation:
    def test_pnl_computed(self, backtester: EconomicsBacktester) -> None:
        events = [_make_event(mid=50, outcome=1)]
        result = backtester.run(events)
        # Model should produce a non-zero PnL (may be positive or negative)
        assert result.total_pnl_cents != 0 or len(result.trades) > 0

    def test_pnl_positive_for_correct_bet(self) -> None:
        """If model says 80% YES and it settles YES, PnL should be positive."""

        class FakeModel:
            def predict_full(self, *a, **kw):
                return {"probability": 0.80, "confidence": 0.6}

            def cache_features(self, *a, **kw):
                pass

        bt = EconomicsBacktester(model=FakeModel(), min_edge_cents=0.0)
        events = [_make_event(mid=50, outcome=1)]
        result = bt.run(events)
        assert result.total_pnl_cents > 0

    def test_pnl_negative_for_wrong_bet(self) -> None:
        """If model says 80% YES but it settles NO, PnL should be negative."""

        class FakeModel:
            def predict_full(self, *a, **kw):
                return {"probability": 0.80, "confidence": 0.6}

            def cache_features(self, *a, **kw):
                pass

        bt = EconomicsBacktester(model=FakeModel(), min_edge_cents=0.0)
        events = [_make_event(mid=50, outcome=0)]
        result = bt.run(events)
        assert result.total_pnl_cents < 0

    def test_no_trade_below_min_edge(self) -> None:
        """With high min_edge, no trades should be placed."""

        class FakeModel:
            def predict_full(self, *a, **kw):
                return {"probability": 0.51, "confidence": 0.6}

            def cache_features(self, *a, **kw):
                pass

        bt = EconomicsBacktester(model=FakeModel(), min_edge_cents=50.0)
        events = [_make_event(mid=50)]
        result = bt.run(events)
        # Edge is only 1¢ (51 - 50), below 50¢ threshold
        for trade in result.trades:
            assert trade.pnl_cents == 0


class TestCalibration:
    def test_calibration_bins_populated(self, backtester: EconomicsBacktester) -> None:
        events = [
            _make_event("KXGDP-26OCT30-T1.0", outcome=1),
            _make_event("KXGDP-26OCT30-T2.0", outcome=1),
            _make_event("KXGDP-26OCT30-T3.0", outcome=0),
        ]
        result = backtester.run(events)
        assert len(result.calibration_bins) > 0

    def test_ece_range(self, backtester: EconomicsBacktester) -> None:
        events = [_make_event()]
        result = backtester.run(events)
        assert 0.0 <= result.calibration_error <= 1.0


class TestGenerateFedEvents:
    def test_generates_events(self) -> None:
        events = EconomicsBacktester.generate_fed_events()
        assert len(events) > 0

    def test_all_parseable(self) -> None:
        from sibyl.domains.economics.parser import EconomicsContractParser

        parser = EconomicsContractParser()
        events = EconomicsBacktester.generate_fed_events()
        for event in events:
            assert parser.can_handle(event.contract_id), f"Cannot handle: {event.contract_id}"
            parsed = parser.parse(event.contract_id)
            assert parsed is not None, f"Cannot parse: {event.contract_id}"

    def test_holds_and_cuts_present(self) -> None:
        events = EconomicsBacktester.generate_fed_events()
        tickers = [e.contract_id for e in events]
        assert any("H0" in t for t in tickers)  # holds
        assert any("-C" in t for t in tickers)  # cuts

    def test_outcomes_valid(self) -> None:
        events = EconomicsBacktester.generate_fed_events()
        for event in events:
            assert event.outcome in (0, 1)

    def test_backtest_runs_on_generated(self, backtester: EconomicsBacktester) -> None:
        """Full integration: generate events → run backtest → get results.

        GDP, because the generated FOMC events get no prediction (#2594): they
        take no trade at all, which the last assertion pins."""
        events = EconomicsBacktester.generate_gdp_events()
        result = backtester.run(events)
        assert result.n_events > 0
        assert 0.0 <= result.accuracy <= 1.0
        assert 0.0 <= result.brier_score <= 1.0
        assert backtester.run(EconomicsBacktester.generate_fed_events()).n_events == 0


class TestUnparseable:
    def test_unparseable_skipped(self) -> None:
        class FakeModel:
            def predict_full(self, *a, **kw):
                return {"probability": 0.50}

            def cache_features(self, *a, **kw):
                pass

        bt = EconomicsBacktester(model=FakeModel())
        events = [
            EconomicsBacktestEvent(
                contract_id="INVALID-TICKER",
                outcome=1,
                event_date=datetime(2025, 1, 1, tzinfo=UTC),
            )
        ]
        result = bt.run(events)
        assert result.n_events == 0
