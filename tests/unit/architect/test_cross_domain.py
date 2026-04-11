"""Tests for the cross-domain correlator."""

import pytest

from sibyl.architect.cross_domain import CrossDomainCorrelator, _pearson
from sibyl.architect.knowledge_graph import KnowledgeGraph
from sibyl.architect.state_collector import DomainSnapshot, SystemSnapshot

_has_duckdb = pytest.importorskip("duckdb") is not None


@pytest.fixture
def kg():
    g = KnowledgeGraph(db_path=":memory:")
    yield g
    g.close()


@pytest.fixture
def correlator():
    return CrossDomainCorrelator(pnl_correlation_threshold=0.5)


def _make_snapshot(**domain_kwargs):
    domains = {}
    for name, kwargs in domain_kwargs.items():
        domains[name] = DomainSnapshot(domain=name, **kwargs)
    return SystemSnapshot(
        timestamp="2026-03-12T10:00:00+00:00",
        domains=domains,
    )


class TestPearson:
    def test_perfect_positive(self):
        assert _pearson([1, 2, 3, 4, 5], [2, 4, 6, 8, 10]) == pytest.approx(1.0)

    def test_perfect_negative(self):
        assert _pearson([1, 2, 3, 4, 5], [10, 8, 6, 4, 2]) == pytest.approx(-1.0)

    def test_uncorrelated(self):
        assert abs(_pearson([1, 2, 3, 4, 5], [5, 1, 5, 1, 5])) < 0.5

    def test_insufficient_data(self):
        assert _pearson([1, 2], [3, 4]) == 0.0

    def test_constant_series(self):
        assert _pearson([5, 5, 5], [1, 2, 3]) == 0.0

    def test_empty_lists(self):
        assert _pearson([], []) == 0.0


class TestCrossDomainCorrelator:
    def test_single_domain_returns_empty(self, correlator, kg):
        snap = _make_snapshot(crypto={"trade_count": 10})
        report = correlator.analyze(snap, kg)
        assert report["active_domains"] == ["crypto"]
        assert report["correlated_pairs"] == []

    def test_no_active_domains(self, correlator, kg):
        snap = _make_snapshot(
            crypto={"trade_count": 0},
            nfl={"trade_count": 0},
        )
        report = correlator.analyze(snap, kg)
        assert report["active_domains"] == []

    def test_two_domains_no_history(self, correlator, kg):
        snap = _make_snapshot(
            crypto={"trade_count": 10},
            nfl={"trade_count": 5},
        )
        report = correlator.analyze(snap, kg)
        assert len(report["active_domains"]) == 2
        # No historical data → correlation is 0
        assert "crypto:nfl" in report["pnl_correlations"]

    def test_drawdown_convergence_triggered(self, correlator, kg):
        snap = _make_snapshot(
            crypto={"trade_count": 10, "drawdown_pct": 0.05},
            nfl={"trade_count": 5, "drawdown_pct": 0.06},
            economics={"trade_count": 8, "drawdown_pct": 0.04},
        )
        report = correlator.analyze(snap, kg)
        assert report["drawdown_convergence"] is True

    def test_drawdown_convergence_not_triggered(self, correlator, kg):
        snap = _make_snapshot(
            crypto={"trade_count": 10, "drawdown_pct": 0.05},
            nfl={"trade_count": 5, "drawdown_pct": 0.01},
            economics={"trade_count": 8, "drawdown_pct": 0.02},
        )
        report = correlator.analyze(snap, kg)
        assert report["drawdown_convergence"] is False

    def test_regime_alignment_all_same(self, correlator, kg):
        snap = _make_snapshot(
            crypto={"trade_count": 10, "kill_switch": False},
            nfl={"trade_count": 5, "kill_switch": False},
        )
        report = correlator.analyze(snap, kg)
        assert report["regime_alignment"] == 1.0

    def test_regime_alignment_mixed(self, correlator, kg):
        snap = _make_snapshot(
            crypto={"trade_count": 10, "kill_switch": True},
            nfl={"trade_count": 5, "kill_switch": False},
        )
        report = correlator.analyze(snap, kg)
        assert report["regime_alignment"] == 0.5

    def test_risk_flags_on_convergence(self, correlator, kg):
        snap = _make_snapshot(
            crypto={"trade_count": 10, "drawdown_pct": 0.05},
            nfl={"trade_count": 5, "drawdown_pct": 0.06},
            economics={"trade_count": 8, "drawdown_pct": 0.04},
        )
        report = correlator.analyze(snap, kg)
        assert any("drawing down" in f for f in report["risk_flags"])

    def test_five_domains(self, correlator, kg):
        snap = _make_snapshot(
            crypto={"trade_count": 10},
            nfl={"trade_count": 5},
            economics={"trade_count": 8},
            mlb={"trade_count": 3},
            weather={"trade_count": 7},
        )
        report = correlator.analyze(snap, kg)
        assert len(report["active_domains"]) == 5
        # 5 choose 2 = 10 pairs
        assert len(report["pnl_correlations"]) == 10

    @pytest.mark.skipif(not _has_duckdb, reason="duckdb not installed")
    def test_correlated_pairs_above_threshold(self, correlator, kg):
        """When historical data shows correlation above threshold."""
        snap = _make_snapshot(
            crypto={"trade_count": 10},
            economics={"trade_count": 5},
        )
        # Inject correlated equity series into KG
        # Use dates relative to now so the regime_window query always finds them.
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        for i in range(10):
            ts = (now - timedelta(days=i)).strftime("%Y-%m-%dT%H:%M:%S")
            kg._conn.execute(
                "INSERT INTO domain_snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ts,
                    "crypto",
                    100_000 + i * 1000,
                    0.0,
                    i,
                    0.5,
                    0,
                    False,
                    None,
                    None,
                ],
            )
            kg._conn.execute(
                "INSERT INTO domain_snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ts,
                    "economics",
                    100_000 + i * 800,  # Similar trend
                    0.0,
                    i,
                    0.5,
                    0,
                    False,
                    None,
                    None,
                ],
            )

        report = correlator.analyze(snap, kg)
        # Should detect high correlation
        assert report["pnl_correlations"]["crypto:economics"] > 0.9

    def test_low_threshold_correlator(self, kg):
        correlator = CrossDomainCorrelator(pnl_correlation_threshold=0.1)
        snap = _make_snapshot(
            crypto={"trade_count": 10},
            nfl={"trade_count": 5},
        )
        report = correlator.analyze(snap, kg)
        # Even 0 correlation won't trigger at 0.1 threshold without data
        assert isinstance(report["correlated_pairs"], list)
