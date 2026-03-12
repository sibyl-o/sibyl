"""Tests for transaction cost analyzer.

Covers 3-way slippage decomposition (spread + timing + impact), report
generation (mean/median/p95), per-exchange breakdown, outlier detection,
persistence, and edge cases.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.monitoring.transaction_cost import (
    SlippageDecomposition,
    TCAReport,
    TransactionCostAnalyzer,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def analyzer() -> TransactionCostAnalyzer:
    return TransactionCostAnalyzer()


def _record(
    analyzer: TransactionCostAnalyzer,
    *,
    contract_id: str = "KXBTC-UP-50K",
    side: str = "buy",
    signal_mid: int = 50,
    signal_spread: int = 4,
    fill_price: int = 52,
    fill_mid: int = 51,
    signal_time: float = 1000.0,
    fill_time: float = 1001.0,
    quantity: int = 1,
    exchange: str = "kalshi",
) -> SlippageDecomposition:
    """Convenience helper to record a trade and return decomposition."""
    return analyzer.record_trade(
        contract_id=contract_id,
        side=side,
        signal_mid_cents=signal_mid,
        signal_spread_cents=signal_spread,
        fill_price_cents=fill_price,
        fill_mid_cents=fill_mid,
        signal_time=signal_time,
        fill_time=fill_time,
        quantity=quantity,
        exchange=exchange,
    )


# ---------------------------------------------------------------------------
# Basic 3-way decomposition
# ---------------------------------------------------------------------------


class TestBasicDecomposition:
    """Core 3-way decomposition: spread + timing + impact."""

    def test_basic_buy_decomposition(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Buy: spread, timing drift, and impact all computed correctly."""
        # mid=50, spread=4 => half-spread=2 => spread_bps = 2/50*10000 = 400
        # fill_mid=52 => timing = |52-50|/50*10000 = 400
        # fill_price=54, fill_mid=52 => impact = (54-52)/50*10000 = 400
        result = _record(
            analyzer,
            signal_mid=50,
            signal_spread=4,
            fill_price=54,
            fill_mid=52,
        )
        assert result.spread_bps == pytest.approx(400.0)
        assert result.timing_bps == pytest.approx(400.0)
        assert result.impact_bps == pytest.approx(400.0)
        assert result.total_bps == pytest.approx(1200.0)

    def test_basic_sell_decomposition(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Sell: impact uses inverted sign convention."""
        # mid=50, spread=4 => spread_bps = 400
        # fill_mid=48 => timing = |48-50|/50*10000 = 400
        # sell: impact = (fill_mid - fill_price)/mid = (48-46)/50*10000 = 400
        result = _record(
            analyzer,
            side="sell",
            signal_mid=50,
            signal_spread=4,
            fill_price=46,
            fill_mid=48,
        )
        assert result.spread_bps == pytest.approx(400.0)
        assert result.timing_bps == pytest.approx(400.0)
        assert result.impact_bps == pytest.approx(400.0)
        assert result.total_bps == pytest.approx(1200.0)
        assert result.side == "sell"

    def test_zero_spread(self, analyzer: TransactionCostAnalyzer) -> None:
        """Zero spread => spread_bps = 0."""
        result = _record(
            analyzer,
            signal_mid=50,
            signal_spread=0,
            fill_price=52,
            fill_mid=50,
        )
        assert result.spread_bps == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Component: spread
# ---------------------------------------------------------------------------


class TestSpreadComponent:
    """Verify spread_bps calculation for various spreads."""

    def test_spread_2_cent(self, analyzer: TransactionCostAnalyzer) -> None:
        """2-cent spread on mid=50."""
        result = _record(
            analyzer,
            signal_mid=50,
            signal_spread=2,
            fill_price=50,
            fill_mid=50,
        )
        # half-spread = 1, 1/50*10000 = 200
        assert result.spread_bps == pytest.approx(200.0)

    def test_spread_10_cent(self, analyzer: TransactionCostAnalyzer) -> None:
        """10-cent spread on mid=50 (illiquid)."""
        result = _record(
            analyzer,
            signal_mid=50,
            signal_spread=10,
            fill_price=50,
            fill_mid=50,
        )
        # half-spread = 5, 5/50*10000 = 1000
        assert result.spread_bps == pytest.approx(1000.0)

    def test_spread_scales_with_mid(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Same spread, different mid => different bps."""
        r1 = _record(
            analyzer,
            contract_id="A",
            signal_mid=50,
            signal_spread=4,
            fill_price=50,
            fill_mid=50,
        )
        r2 = _record(
            analyzer,
            contract_id="B",
            signal_mid=25,
            signal_spread=4,
            fill_price=25,
            fill_mid=25,
        )
        # mid=50: 2/50*10000 = 400; mid=25: 2/25*10000 = 800
        assert r1.spread_bps == pytest.approx(400.0)
        assert r2.spread_bps == pytest.approx(800.0)


# ---------------------------------------------------------------------------
# Component: timing
# ---------------------------------------------------------------------------


class TestTimingComponent:
    """Verify timing_bps calculation for various drifts."""

    def test_timing_no_drift(self, analyzer: TransactionCostAnalyzer) -> None:
        """No mid drift => timing = 0."""
        result = _record(
            analyzer,
            signal_mid=50,
            fill_mid=50,
            signal_spread=4,
            fill_price=52,
        )
        assert result.timing_bps == pytest.approx(0.0)

    def test_timing_adverse_drift(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Mid moved against us (buy, mid up)."""
        result = _record(
            analyzer,
            signal_mid=50,
            fill_mid=53,
            signal_spread=4,
            fill_price=54,
        )
        # timing = |53-50|/50*10000 = 600
        assert result.timing_bps == pytest.approx(600.0)

    def test_timing_favorable_drift(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Mid moved in our favor (buy, mid down) => still positive (abs)."""
        result = _record(
            analyzer,
            signal_mid=50,
            fill_mid=47,
            signal_spread=4,
            fill_price=48,
        )
        # timing = |47-50|/50*10000 = 600
        assert result.timing_bps == pytest.approx(600.0)


# ---------------------------------------------------------------------------
# Component: impact
# ---------------------------------------------------------------------------


class TestImpactComponent:
    """Verify impact_bps calculation for buys and sells."""

    def test_impact_buy_above_mid(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Buy: filled above fill mid => positive impact (cost)."""
        result = _record(
            analyzer,
            side="buy",
            signal_mid=50,
            fill_mid=50,
            fill_price=53,
            signal_spread=0,
        )
        # impact = (53-50)/50*10000 = 600
        assert result.impact_bps == pytest.approx(600.0)

    def test_impact_buy_below_mid(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Buy: filled below fill mid => negative impact (price improvement)."""
        result = _record(
            analyzer,
            side="buy",
            signal_mid=50,
            fill_mid=50,
            fill_price=48,
            signal_spread=0,
        )
        # impact = (48-50)/50*10000 = -400
        assert result.impact_bps == pytest.approx(-400.0)

    def test_impact_sell_below_mid(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Sell: filled below fill mid => positive impact (cost)."""
        result = _record(
            analyzer,
            side="sell",
            signal_mid=50,
            fill_mid=50,
            fill_price=47,
            signal_spread=0,
        )
        # impact = (50-47)/50*10000 = 600
        assert result.impact_bps == pytest.approx(600.0)

    def test_impact_sell_above_mid(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Sell: filled above fill mid => negative impact (price improvement)."""
        result = _record(
            analyzer,
            side="sell",
            signal_mid=50,
            fill_mid=50,
            fill_price=53,
            signal_spread=0,
        )
        # impact = (50-53)/50*10000 = -600
        assert result.impact_bps == pytest.approx(-600.0)

    def test_impact_fill_at_mid(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Fill at exactly fill_mid => zero impact."""
        result = _record(
            analyzer,
            signal_mid=50,
            fill_mid=50,
            fill_price=50,
            signal_spread=0,
        )
        assert result.impact_bps == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Consistency: total = spread + timing + impact
# ---------------------------------------------------------------------------


class TestConsistency:
    """Verify the total = spread + timing + impact identity."""

    @pytest.mark.parametrize(
        ("side", "mid", "spread", "fill_price", "fill_mid"),
        [
            ("buy", 50, 4, 54, 52),
            ("sell", 50, 4, 46, 48),
            ("buy", 25, 2, 28, 26),
            ("sell", 80, 6, 75, 78),
            ("buy", 50, 0, 50, 50),
            ("buy", 1, 1, 2, 1),
            ("sell", 99, 1, 98, 99),
        ],
    )
    def test_total_equals_sum(
        self,
        analyzer: TransactionCostAnalyzer,
        side: str,
        mid: int,
        spread: int,
        fill_price: int,
        fill_mid: int,
    ) -> None:
        result = _record(
            analyzer,
            side=side,
            signal_mid=mid,
            signal_spread=spread,
            fill_price=fill_price,
            fill_mid=fill_mid,
        )
        assert result.total_bps == pytest.approx(
            result.spread_bps + result.timing_bps + result.impact_bps,
        )


# ---------------------------------------------------------------------------
# Report: mean / median / p95
# ---------------------------------------------------------------------------


class TestReport:
    """Report generation and aggregation."""

    def test_report_empty(self, analyzer: TransactionCostAnalyzer) -> None:
        """No trades => None."""
        assert analyzer.get_report() is None

    def test_report_single_trade(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Single trade: median = mean = that trade."""
        _record(
            analyzer,
            signal_mid=50,
            signal_spread=4,
            fill_price=53,
            fill_mid=51,
        )
        report = analyzer.get_report()
        assert report is not None
        assert report.trade_count == 1
        assert report.mean_total_bps == report.median_total_bps

    def test_report_means(self, analyzer: TransactionCostAnalyzer) -> None:
        """Mean of two trades."""
        # Trade 1: spread=400, timing=200, impact=600 => total=1200
        _record(
            analyzer,
            contract_id="A",
            signal_mid=50,
            signal_spread=4,
            fill_price=54,
            fill_mid=51,
        )
        # Trade 2: spread=200, timing=0, impact=200 => total=400
        _record(
            analyzer,
            contract_id="B",
            signal_mid=50,
            signal_spread=2,
            fill_price=51,
            fill_mid=50,
        )
        report = analyzer.get_report()
        assert report is not None
        assert report.trade_count == 2
        assert report.mean_spread_bps == pytest.approx(300.0)  # (400+200)/2
        assert report.mean_timing_bps == pytest.approx(100.0)  # (200+0)/2
        assert report.mean_impact_bps == pytest.approx(400.0)  # (600+200)/2
        assert report.mean_total_bps == pytest.approx(800.0)  # (1200+400)/2

    def test_report_median_odd(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Median with odd count picks the middle value."""
        # Three trades with total_bps: 200, 400, 600
        for i, (fp, fm) in enumerate([(51, 50), (52, 50), (53, 50)]):
            _record(
                analyzer,
                contract_id=f"C{i}",
                signal_mid=50,
                signal_spread=0,
                fill_price=fp,
                fill_mid=fm,
                signal_time=float(1000 + i),
                fill_time=float(1001 + i),
            )
        report = analyzer.get_report()
        assert report is not None
        # sorted totals: 200, 400, 600 => median at index 1 = 400
        assert report.median_total_bps == pytest.approx(400.0)

    def test_report_p95(self, analyzer: TransactionCostAnalyzer) -> None:
        """p95 with 20 trades picks floor(20 * 0.95) = index 19."""
        # 20 trades with total_bps = 100, 200, ..., 2000
        for i in range(20):
            fill_price = 50 + (i + 1)
            _record(
                analyzer,
                contract_id=f"C{i}",
                signal_mid=50,
                signal_spread=0,
                fill_price=fill_price,
                fill_mid=50,
                signal_time=float(1000 + i),
                fill_time=float(1001 + i),
            )
        report = analyzer.get_report()
        assert report is not None
        # sorted totals: 200, 400, ..., 4000 bps
        # p95 index = int(20 * 0.95) = 19 => last element = 4000
        assert report.p95_total_bps == pytest.approx(4000.0)

    def test_report_cost_per_contract(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """cost_per_contract_cents = mean_total_bps * avg_mid / 10000."""
        # Two trades, mid=50 and mid=50 => avg_mid=50
        _record(
            analyzer,
            contract_id="A",
            signal_mid=50,
            signal_spread=4,
            fill_price=53,
            fill_mid=51,
        )
        _record(
            analyzer,
            contract_id="B",
            signal_mid=50,
            signal_spread=4,
            fill_price=53,
            fill_mid=51,
        )
        report = analyzer.get_report()
        assert report is not None
        expected = report.mean_total_bps * 50 / 10_000
        assert report.cost_per_contract_cents == pytest.approx(expected)

    def test_report_period_label(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Report carries the period label."""
        _record(analyzer)
        report = analyzer.get_report(period="2026-02")
        assert report is not None
        assert report.period == "2026-02"


# ---------------------------------------------------------------------------
# Per-exchange breakdown
# ---------------------------------------------------------------------------


class TestByExchange:
    """Per-exchange TCA reports."""

    def test_separate_reports(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Kalshi and Polymarket trades get separate reports."""
        _record(analyzer, contract_id="K1", exchange="kalshi")
        _record(analyzer, contract_id="P1", exchange="polymarket")

        by_ex = analyzer.get_report_by_exchange()
        assert "kalshi" in by_ex
        assert "polymarket" in by_ex
        assert by_ex["kalshi"].trade_count == 1
        assert by_ex["polymarket"].trade_count == 1

    def test_missing_exchange_absent(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Only kalshi trades => no polymarket key."""
        _record(analyzer, exchange="kalshi")
        by_ex = analyzer.get_report_by_exchange()
        assert "kalshi" in by_ex
        assert "polymarket" not in by_ex

    def test_empty_analyzer(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """No trades => empty dict."""
        assert analyzer.get_report_by_exchange() == {}


# ---------------------------------------------------------------------------
# Outliers
# ---------------------------------------------------------------------------


class TestOutliers:
    """Outlier detection by total_bps threshold."""

    def test_threshold_filtering(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Only trades above threshold are returned."""
        # total_bps ~ 200
        _record(
            analyzer,
            contract_id="LOW",
            signal_mid=50,
            signal_spread=0,
            fill_price=51,
            fill_mid=50,
        )
        # total_bps ~ 1200
        _record(
            analyzer,
            contract_id="HIGH",
            signal_mid=50,
            signal_spread=0,
            fill_price=56,
            fill_mid=50,
        )
        outliers = analyzer.get_outliers(threshold_bps=500.0)
        assert len(outliers) == 1
        assert outliers[0].contract_id == "HIGH"

    def test_sorted_descending(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Outliers sorted by total_bps descending."""
        for i, fp in enumerate([53, 56, 54]):
            _record(
                analyzer,
                contract_id=f"C{i}",
                signal_mid=50,
                signal_spread=0,
                fill_price=fp,
                fill_mid=50,
                signal_time=float(1000 + i),
                fill_time=float(1001 + i),
            )
        outliers = analyzer.get_outliers(threshold_bps=0.0)
        assert len(outliers) == 3
        assert outliers[0].total_bps >= outliers[1].total_bps >= outliers[2].total_bps

    def test_empty_when_all_below(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """All below threshold => empty list."""
        _record(
            analyzer,
            signal_mid=50,
            signal_spread=0,
            fill_price=51,
            fill_mid=50,
        )
        outliers = analyzer.get_outliers(threshold_bps=10_000.0)
        assert outliers == []

    def test_empty_analyzer(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """No trades => empty outlier list."""
        assert analyzer.get_outliers() == []


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


class TestPersistence:
    """Save/load round-trip tests."""

    def test_save_load_roundtrip(
        self,
        analyzer: TransactionCostAnalyzer,
        tmp_path: Path,
    ) -> None:
        """History and mids survive JSON save + load."""
        _record(analyzer, contract_id="A", signal_mid=50)
        _record(analyzer, contract_id="B", signal_mid=60, signal_time=2000.0, fill_time=2001.0)

        path = tmp_path / "tca.json"
        analyzer.save(path)

        loaded = TransactionCostAnalyzer.load(path)
        report_orig = analyzer.get_report()
        report_loaded = loaded.get_report()

        assert report_orig is not None
        assert report_loaded is not None
        assert report_loaded.trade_count == report_orig.trade_count
        assert report_loaded.mean_total_bps == pytest.approx(
            report_orig.mean_total_bps,
        )
        assert report_loaded.cost_per_contract_cents == pytest.approx(
            report_orig.cost_per_contract_cents,
        )

    def test_save_load_empty(
        self,
        analyzer: TransactionCostAnalyzer,
        tmp_path: Path,
    ) -> None:
        """Empty analyzer round-trips cleanly."""
        path = tmp_path / "empty.json"
        analyzer.save(path)

        data = json.loads(path.read_text())
        assert data["history"] == []
        assert data["mids"] == []

        loaded = TransactionCostAnalyzer.load(path)
        assert loaded.get_report() is None

    def test_save_creates_parent_dirs(
        self,
        analyzer: TransactionCostAnalyzer,
        tmp_path: Path,
    ) -> None:
        """Save creates parent directories if needed."""
        _record(analyzer)
        path = tmp_path / "nested" / "dir" / "tca.json"
        analyzer.save(path)
        assert path.is_file()

    def test_load_preserves_exchange(
        self,
        analyzer: TransactionCostAnalyzer,
        tmp_path: Path,
    ) -> None:
        """Exchange field survives save/load for by-exchange reports."""
        _record(analyzer, contract_id="K1", exchange="kalshi")
        _record(
            analyzer,
            contract_id="P1",
            exchange="polymarket",
            signal_time=2000.0,
            fill_time=2001.0,
        )

        path = tmp_path / "tca.json"
        analyzer.save(path)
        loaded = TransactionCostAnalyzer.load(path)

        by_ex = loaded.get_report_by_exchange()
        assert "kalshi" in by_ex
        assert "polymarket" in by_ex


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    """Guard rails and boundary conditions."""

    def test_zero_mid_returns_zero_decomposition(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Zero mid => zero-valued SlippageDecomposition (not None)."""
        result = _record(
            analyzer,
            signal_mid=0,
            signal_spread=0,
            fill_price=0,
            fill_mid=0,
        )
        assert result.spread_bps == 0.0
        assert result.timing_bps == 0.0
        assert result.impact_bps == 0.0
        assert result.total_bps == 0.0

    def test_negative_delay_seconds(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Fill time before signal time => negative delay (clock skew)."""
        result = _record(
            analyzer,
            signal_time=1001.0,
            fill_time=1000.0,
        )
        assert result.delay_seconds == pytest.approx(-1.0)

    def test_fill_at_mid_zero_impact(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Fill at exactly fill_mid => zero impact."""
        result = _record(
            analyzer,
            signal_mid=50,
            fill_mid=50,
            fill_price=50,
            signal_spread=4,
        )
        assert result.impact_bps == pytest.approx(0.0)

    def test_price_improvement_negative_impact(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Buy below fill mid => negative impact (price improvement)."""
        result = _record(
            analyzer,
            side="buy",
            signal_mid=50,
            fill_mid=50,
            fill_price=48,
            signal_spread=0,
        )
        assert result.impact_bps < 0.0

    def test_negative_total_bps_possible(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Price improvement can exceed spread + timing => negative total."""
        result = _record(
            analyzer,
            side="buy",
            signal_mid=50,
            signal_spread=2,
            fill_price=46,
            fill_mid=50,
        )
        # spread = 200, timing = 0, impact = (46-50)/50*10000 = -800
        # total = 200 + 0 + (-800) = -600
        assert result.total_bps == pytest.approx(-600.0)
        assert result.total_bps < 0.0

    def test_one_cent_mid(self, analyzer: TransactionCostAnalyzer) -> None:
        """Extreme low probability contract (1 cent mid)."""
        result = _record(
            analyzer,
            signal_mid=1,
            signal_spread=1,
            fill_price=2,
            fill_mid=1,
        )
        # spread = 0.5/1*10000 = 5000
        # timing = 0
        # impact = (2-1)/1*10000 = 10000
        assert result.spread_bps == pytest.approx(5000.0)
        assert result.impact_bps == pytest.approx(10_000.0)

    def test_99_cent_mid(self, analyzer: TransactionCostAnalyzer) -> None:
        """Near-certainty contract (99 cent mid)."""
        result = _record(
            analyzer,
            signal_mid=99,
            signal_spread=2,
            fill_price=99,
            fill_mid=99,
        )
        # spread = 1/99*10000 ~ 101.01
        assert result.spread_bps == pytest.approx(1 / 99 * 10_000)

    def test_exchange_field_stored(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Exchange field is stored on the decomposition."""
        result = _record(analyzer, exchange="polymarket")
        assert result.exchange == "polymarket"

    def test_contract_id_stored(
        self,
        analyzer: TransactionCostAnalyzer,
    ) -> None:
        """Contract ID is stored on the decomposition."""
        result = _record(analyzer, contract_id="MY-CONTRACT")
        assert result.contract_id == "MY-CONTRACT"


# ---------------------------------------------------------------------------
# Data class behavior
# ---------------------------------------------------------------------------


class TestDataClasses:
    """Frozen dataclass immutability."""

    def test_slippage_decomposition_immutable(self) -> None:
        s = SlippageDecomposition(
            contract_id="C1",
            side="buy",
            exchange="kalshi",
            spread_bps=100.0,
            timing_bps=50.0,
            impact_bps=25.0,
            total_bps=175.0,
            delay_seconds=1.0,
        )
        with pytest.raises(AttributeError):
            s.total_bps = 999.0  # type: ignore[misc]

    def test_tca_report_immutable(self) -> None:
        r = TCAReport(
            period="all",
            trade_count=1,
            mean_spread_bps=100.0,
            mean_timing_bps=50.0,
            mean_impact_bps=25.0,
            mean_total_bps=175.0,
            median_total_bps=175.0,
            p95_total_bps=175.0,
            cost_per_contract_cents=0.875,
        )
        with pytest.raises(AttributeError):
            r.trade_count = 99  # type: ignore[misc]
