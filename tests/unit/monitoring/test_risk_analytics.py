"""Tests for portfolio risk analytics: VaR, stress testing, scenarios."""

from __future__ import annotations

import pytest

from sibyl.monitoring.risk_analytics import (
    BUILTIN_SCENARIOS,
    PortfolioRiskAnalyzer,
    RiskReport,
    StressScenario,
)

# ============================================================
# Fixtures
# ============================================================


@pytest.fixture()
def analyzer() -> PortfolioRiskAnalyzer:
    return PortfolioRiskAnalyzer()


@pytest.fixture()
def sample_positions() -> list[dict]:
    return [
        {"value_cents": 5000, "domain": "crypto"},
        {"value_cents": 3000, "domain": "equities"},
        {"value_cents": 2000, "domain": "nfl"},
    ]


@pytest.fixture()
def sample_equity_series() -> list[int]:
    """100-day equity curve starting at 10000 cents with slight growth."""
    base = 10000
    series = [base]
    for i in range(1, 100):
        # Simulate small daily changes (-2% to +2%)
        change = (i % 7 - 3) * 50  # deterministic pseudo-random
        series.append(max(1, series[-1] + change))
    return series


# ============================================================
# VaR calculation
# ============================================================


class TestComputeVaR:
    def test_empty_returns(self, analyzer):
        var_95, var_99 = analyzer.compute_var(10000, [])
        assert var_95 == 0
        assert var_99 == 0

    def test_all_positive_returns(self, analyzer):
        """If all returns are positive, VaR should be 0."""
        returns = [0.01, 0.02, 0.03, 0.01, 0.02] * 20
        var_95, var_99 = analyzer.compute_var(10000, returns)
        assert var_95 == 0
        assert var_99 == 0

    def test_all_negative_returns(self, analyzer):
        returns = [-0.05] * 100
        var_95, var_99 = analyzer.compute_var(10000, returns)
        assert var_95 == 500  # 5% of 10000
        assert var_99 == 500

    def test_mixed_returns(self, analyzer):
        # 95 positive, 5 negative
        returns = [0.01] * 95 + [-0.10] * 5
        var_95, var_99 = analyzer.compute_var(10000, returns)
        # 5th percentile should hit the -10% returns
        assert var_95 > 0
        assert var_99 >= var_95  # 99% VaR >= 95% VaR

    def test_single_return(self, analyzer):
        var_95, var_99 = analyzer.compute_var(10000, [-0.05])
        assert var_95 == 500
        assert var_99 == 500

    def test_var_scales_with_portfolio(self, analyzer):
        returns = [-0.10] * 100
        var_95_small, _ = analyzer.compute_var(1000, returns)
        var_95_large, _ = analyzer.compute_var(10000, returns)
        assert var_95_large == var_95_small * 10

    def test_var_99_gte_var_95(self, analyzer):
        """99% VaR should always be >= 95% VaR."""
        returns = [0.02] * 90 + [-0.03] * 5 + [-0.08] * 3 + [-0.15] * 2
        var_95, var_99 = analyzer.compute_var(10000, returns)
        assert var_99 >= var_95


# ============================================================
# Stress testing
# ============================================================


class TestStressTest:
    def test_empty_positions(self, analyzer):
        results = analyzer.stress_test([])
        assert results == []

    def test_covid_crash(self, analyzer, sample_positions):
        results = analyzer.stress_test(sample_positions)
        names = [r.name for r in results]
        assert "COVID Crash" in names

    def test_ftx_collapse(self, analyzer, sample_positions):
        results = analyzer.stress_test(sample_positions)
        names = [r.name for r in results]
        assert "FTX Collapse" in names

    def test_all_builtin_scenarios(self, analyzer, sample_positions):
        results = analyzer.stress_test(sample_positions)
        assert len(results) == len(BUILTIN_SCENARIOS)

    def test_worst_first_ordering(self, analyzer, sample_positions):
        results = analyzer.stress_test(sample_positions)
        losses = [r.loss_cents for r in results]
        assert losses == sorted(losses, reverse=True)

    def test_custom_scenario(self, analyzer, sample_positions):
        custom = [StressScenario(name="Test", description="test", shocks={"_default": -0.50})]
        results = analyzer.stress_test(sample_positions, scenarios=custom)
        assert len(results) == 1
        assert results[0].name == "Test"
        # 50% of total (10000) = 5000 loss
        assert results[0].loss_cents == 5000

    def test_domain_specific_shock(self, analyzer):
        positions = [{"value_cents": 10000, "domain": "crypto"}]
        scenario = [
            StressScenario(
                name="Crypto Only",
                description="",
                shocks={"crypto": -0.25, "_default": 0.0},
            )
        ]
        results = analyzer.stress_test(positions, scenarios=scenario)
        assert results[0].loss_cents == 2500

    def test_default_shock_fallback(self, analyzer):
        positions = [{"value_cents": 10000, "domain": "unknown_domain"}]
        scenario = [StressScenario(name="Default", description="", shocks={"_default": -0.20})]
        results = analyzer.stress_test(positions, scenarios=scenario)
        assert results[0].loss_cents == 2000

    def test_loss_pct(self, analyzer, sample_positions):
        results = analyzer.stress_test(sample_positions)
        total = sum(p["value_cents"] for p in sample_positions)
        for r in results:
            expected_pct = r.loss_cents / total if total else 0
            assert abs(r.loss_pct - expected_pct) < 0.01

    def test_zero_shock_no_loss(self, analyzer):
        positions = [{"value_cents": 10000, "domain": "nfl"}]
        scenario = [StressScenario(name="Nothing", description="", shocks={"_default": 0.0})]
        results = analyzer.stress_test(positions, scenarios=scenario)
        assert results[0].loss_cents == 0


# ============================================================
# Concentration
# ============================================================


class TestConcentration:
    def test_empty(self):
        assert PortfolioRiskAnalyzer.concentration([]) == 0.0

    def test_single_position(self):
        pct = PortfolioRiskAnalyzer.concentration([{"value_cents": 5000}])
        assert pct == 100.0

    def test_equal_positions(self):
        positions = [{"value_cents": 2500}] * 4
        pct = PortfolioRiskAnalyzer.concentration(positions)
        assert pct == 25.0

    def test_dominant_position(self):
        positions = [
            {"value_cents": 9000},
            {"value_cents": 500},
            {"value_cents": 500},
        ]
        pct = PortfolioRiskAnalyzer.concentration(positions)
        assert pct == 90.0

    def test_zero_total(self):
        positions = [{"value_cents": 0}]
        assert PortfolioRiskAnalyzer.concentration(positions) == 0.0


# ============================================================
# Domain exposure
# ============================================================


class TestDomainExposure:
    def test_empty(self):
        assert PortfolioRiskAnalyzer.domain_exposure([]) == {}

    def test_single_domain(self):
        positions = [{"value_cents": 1000, "domain": "crypto"}]
        exp = PortfolioRiskAnalyzer.domain_exposure(positions)
        assert exp == {"crypto": 1000}

    def test_multi_domain(self, sample_positions):
        exp = PortfolioRiskAnalyzer.domain_exposure(sample_positions)
        assert exp["crypto"] == 5000
        assert exp["equities"] == 3000
        assert exp["nfl"] == 2000

    def test_aggregation(self):
        positions = [
            {"value_cents": 1000, "domain": "crypto"},
            {"value_cents": 2000, "domain": "crypto"},
        ]
        exp = PortfolioRiskAnalyzer.domain_exposure(positions)
        assert exp["crypto"] == 3000

    def test_missing_domain(self):
        positions = [{"value_cents": 500}]
        exp = PortfolioRiskAnalyzer.domain_exposure(positions)
        assert exp["unknown"] == 500


# ============================================================
# Equity to returns
# ============================================================


class TestEquityToReturns:
    def test_empty(self):
        assert PortfolioRiskAnalyzer.equity_to_returns([]) == []

    def test_single_point(self):
        assert PortfolioRiskAnalyzer.equity_to_returns([10000]) == []

    def test_flat_equity(self):
        returns = PortfolioRiskAnalyzer.equity_to_returns([10000, 10000, 10000])
        assert returns == [0.0, 0.0]

    def test_growth(self):
        returns = PortfolioRiskAnalyzer.equity_to_returns([10000, 10100])
        assert abs(returns[0] - 0.01) < 1e-10

    def test_loss(self):
        returns = PortfolioRiskAnalyzer.equity_to_returns([10000, 9500])
        assert abs(returns[0] - (-0.05)) < 1e-10

    def test_zero_prev(self):
        returns = PortfolioRiskAnalyzer.equity_to_returns([0, 100])
        assert returns == [0.0]


# ============================================================
# Daily report
# ============================================================


class TestDailyReport:
    def test_empty_positions(self, analyzer):
        report = analyzer.daily_report([])
        assert report.portfolio_value_cents == 0
        assert report.position_count == 0
        assert report.var_95_cents == 0

    def test_report_with_positions(self, analyzer, sample_positions, sample_equity_series):
        report = analyzer.daily_report(sample_positions, sample_equity_series)
        assert report.portfolio_value_cents == 10000
        assert report.position_count == 3
        assert report.date  # non-empty string
        assert len(report.scenarios) == len(BUILTIN_SCENARIOS)

    def test_concentration_in_report(self, analyzer, sample_positions):
        report = analyzer.daily_report(sample_positions)
        assert report.concentration_pct == 50.0  # 5000/10000

    def test_domain_exposure_in_report(self, analyzer, sample_positions):
        report = analyzer.daily_report(sample_positions)
        assert "crypto" in report.domain_exposure
        assert report.domain_exposure["crypto"] == 5000

    def test_worst_scenario(self, analyzer, sample_positions):
        report = analyzer.daily_report(sample_positions)
        assert report.worst_scenario in [s.name for s in BUILTIN_SCENARIOS]
        assert report.max_stress_loss_cents > 0

    def test_no_equity_series(self, analyzer, sample_positions):
        report = analyzer.daily_report(sample_positions, equity_series=None)
        assert report.var_95_cents == 0
        assert report.var_99_cents == 0

    def test_lookback_trimming(self, sample_positions):
        analyzer = PortfolioRiskAnalyzer(lookback_days=10)
        equity = list(range(10000, 10500, 1))  # 500 points
        report = analyzer.daily_report(sample_positions, equity)
        # Should still compute without error
        assert isinstance(report, RiskReport)


# ============================================================
# Serialization
# ============================================================


class TestReportToDict:
    def test_roundtrip(self, analyzer, sample_positions, sample_equity_series):
        report = analyzer.daily_report(sample_positions, sample_equity_series)
        d = analyzer.report_to_dict(report)
        assert d["portfolio_value_cents"] == 10000
        assert d["position_count"] == 3
        assert isinstance(d["scenarios"], list)
        assert isinstance(d["domain_exposure"], dict)

    def test_scenarios_serialized(self, analyzer, sample_positions):
        report = analyzer.daily_report(sample_positions)
        d = analyzer.report_to_dict(report)
        for s in d["scenarios"]:
            assert "name" in s
            assert "loss_cents" in s
            assert "loss_pct" in s


# ============================================================
# Builtin scenarios
# ============================================================


class TestBuiltinScenarios:
    def test_four_scenarios(self):
        assert len(BUILTIN_SCENARIOS) == 4

    def test_all_have_names(self):
        for s in BUILTIN_SCENARIOS:
            assert s.name
            assert s.description
            assert "_default" in s.shocks

    def test_covid_has_reference_date(self):
        covid = next(s for s in BUILTIN_SCENARIOS if "COVID" in s.name)
        assert covid.reference_date == "2020-03-16"

    def test_ftx_has_reference_date(self):
        ftx = next(s for s in BUILTIN_SCENARIOS if "FTX" in s.name)
        assert ftx.reference_date == "2022-11-08"


# ============================================================
# Audit 2026-05-02 J — ES (CVaR) + USD-converted dict fields
# ============================================================


class TestComputeES:
    """ES (Expected Shortfall / CVaR) is the average loss in the worst tail.
    Always >= the corresponding VaR by construction."""

    def test_returns_zero_for_empty_history(self, analyzer):
        es_95, es_99 = analyzer.compute_es(10000, [])
        assert es_95 == 0
        assert es_99 == 0

    def test_es_geq_var(self, analyzer):
        """ES_95 >= VaR_95 (CVaR is expected loss conditional on loss > VaR)."""
        returns = [-0.01, -0.03, -0.05, -0.10, 0.02, 0.04, -0.08, 0.01]
        var_95, _ = analyzer.compute_var(10000, returns)
        es_95, _ = analyzer.compute_es(10000, returns)
        assert es_95 >= var_95

    def test_known_tail_avg(self, analyzer):
        """20 returns, worst 5% (= 1 obs) is -0.30 → ES_95 = 0.30 * 10000."""
        returns = [-0.30] + [0.01] * 19
        es_95, _ = analyzer.compute_es(10000, returns)
        assert es_95 == 3000

    def test_es_99_is_worst_only(self, analyzer):
        """For 100 obs, worst 1% = 1 obs. ES_99 = single worst loss."""
        returns = [-0.50] + [-0.01] * 99
        _, es_99 = analyzer.compute_es(10000, returns)
        assert es_99 == 5000

    def test_all_positive_returns_es_zero(self, analyzer):
        """No losses → ES is zero (max(0, -mean) clamps positive returns)."""
        returns = [0.01, 0.02, 0.03, 0.04, 0.05]
        es_95, es_99 = analyzer.compute_es(10000, returns)
        assert es_95 == 0
        assert es_99 == 0


class TestReportToDictUSDFields:
    """report_to_dict emits both `_cents` and `_usd` fields so Grafana
    stat panels (Infinity datasource) can read USD directly without
    client-side division."""

    def test_emits_both_var_and_es_in_both_units(self, analyzer):
        positions = [{"value_cents": 100_000, "domain": "x"}]
        equity = [100_000, 99_000, 101_000, 98_000, 100_500]
        report = analyzer.daily_report(positions, equity)
        d = analyzer.report_to_dict(report)
        for key in (
            "var_95_cents",
            "var_99_cents",
            "var_95_usd",
            "var_99_usd",
            "es_95_cents",
            "es_99_cents",
            "es_95_usd",
            "es_99_usd",
        ):
            assert key in d, f"missing {key}"

    def test_usd_is_cents_divided_by_100(self, analyzer):
        positions = [{"value_cents": 100_000, "domain": "x"}]
        equity = [100_000, 90_000, 100_000, 80_000, 100_000]
        report = analyzer.daily_report(positions, equity)
        d = analyzer.report_to_dict(report)
        if d["var_95_cents"] > 0:
            assert abs(d["var_95_usd"] - d["var_95_cents"] / 100.0) < 0.01
        if d["es_95_cents"] > 0:
            assert abs(d["es_95_usd"] - d["es_95_cents"] / 100.0) < 0.01


class TestPerStrategyVaR:
    """Per-strategy returns pooling + snapshot de-dup (2026-05-29 audit).

    Flat-concatenating pnl_history across strategies of different scale
    injected fake ±80% boundary days, and per-loop-tick oversampling flooded
    the distribution with zeros — together they collapsed VaR to a spurious
    $0.00 on a clearly-at-risk book."""

    def test_dedupe_consecutive_collapses_runs(self):
        d = PortfolioRiskAnalyzer._dedupe_consecutive
        assert d([5, 5, 5, 6, 6, 5]) == [5, 6, 5]
        assert d([]) == []
        assert d([1]) == [1]
        assert d([2, 2, 2]) == [2]

    def test_per_strategy_pooling_gives_nonzero_var(self, analyzer):
        # Two strategies of very different scale, each with real moves.
        a = [1_000_000, 1_000_000, 1_000_000, 980_000, 980_000, 950_000]
        b = [10_000, 10_000, 10_100, 10_000]
        positions = [{"value_cents": 1_000_000, "domain": "x"}]
        rpt = analyzer.daily_report(positions, equity_series_by_strategy=[a, b])
        assert rpt.var_95_cents > 0  # was 0 under the degenerate flat-concat path

    def test_oversampled_identical_no_longer_zeros_var(self, analyzer):
        # 200 identical snapshots (per-loop-tick writes) + a few real moves.
        series = [1_000_000] * 200 + [950_000, 1_000_000, 900_000]
        positions = [{"value_cents": 1_000_000, "domain": "x"}]
        rpt = analyzer.daily_report(positions, equity_series_by_strategy=[series])
        assert rpt.var_95_cents > 0

    def test_flat_equity_series_still_supported(self, analyzer):
        # Back-compat: the single equity_series path still computes cleanly.
        series = [1_000_000, 990_000, 1_000_000, 980_000, 1_000_000]
        positions = [{"value_cents": 1_000_000, "domain": "x"}]
        rpt = analyzer.daily_report(positions, equity_series=series)
        assert rpt.var_95_cents >= 0

    def test_by_strategy_takes_precedence_over_flat(self, analyzer):
        positions = [{"value_cents": 1_000_000, "domain": "x"}]
        # If by_strategy is provided it is used; flat is ignored.
        rpt = analyzer.daily_report(
            positions,
            equity_series=[1, 2, 3],  # would be nonsense if used
            equity_series_by_strategy=[[1_000_000, 950_000, 1_000_000, 900_000]],
        )
        assert rpt.var_95_cents > 0
