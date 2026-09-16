"""Timestamp and quantity contracts for the Architect's correlation evidence."""

from types import SimpleNamespace

import pytest

from sibyl.architect.cross_domain import CrossDomainCorrelator
from sibyl.architect.state_collector import DomainSnapshot, SystemSnapshot


class History:
    def __init__(self, rows):
        self.rows = rows
        self.logged = []

    def domain_trend(self, domain, days):
        return self.rows[domain]

    def log_cross_domain_corr(self, a, b, *, pnl_corr):
        self.logged.append((a, b, pnl_corr))


def rows(values, *, month=1):
    return [
        {"ts": f"2026-{month:02d}-{i + 1:02d}T00:00:00+00:00", "equity_cents": value}
        for i, value in enumerate(values)
    ]


def analyze(a, b):
    history = History({"nfl": a, "mlb": b})
    snapshot = SystemSnapshot(
        timestamp="2026-09-16T00:00:00+00:00",
        domains={name: DomainSnapshot(domain=name, trade_count=10) for name in history.rows},
    )
    return CrossDomainCorrelator().analyze(snapshot, history), history


def test_disjoint_calendars_cannot_create_correlation():
    report, history = analyze(rows([100, 110, 120, 130]), rows([100, 110, 120, 130], month=2))
    assert report["pnl_correlations"]["nfl:mlb"] is None
    assert report["correlated_pairs"] == []
    assert history.logged == []


def test_correlates_returns_not_trending_nav_levels():
    # Returns are [0.1, 0.2, 0.1] and [0.2, 0.1, 0.2]: exactly opposite.
    report, _ = analyze(rows([100, 110, 132, 145.2]), rows([100, 120, 132, 158.4]))
    assert report["pnl_correlations"]["nfl:mlb"] == pytest.approx(-1.0)


def test_requires_same_start_and_end_for_each_return():
    a = rows([100, 110, 132, 145.2, 150])
    b = rows([100, 120, 132, 158.4, 170])
    del b[1]
    report, _ = analyze(a, b)
    assert report["pnl_correlations"]["nfl:mlb"] is None  # only two shared intervals


@pytest.mark.parametrize("bad", [0, -10, float("nan"), float("inf"), None])
def test_invalid_nav_does_not_bridge_a_missing_interval(bad):
    report, _ = analyze(rows([100, 110, bad, 145.2, 150]), rows([100, 120, 132, 158.4, 170]))
    assert report["pnl_correlations"]["nfl:mlb"] is None


def test_constant_return_series_has_no_defined_correlation():
    report, _ = analyze(rows([100, 200, 400, 800]), rows([100, 120, 132, 158.4]))
    assert report["pnl_correlations"]["nfl:mlb"] is None


def test_healthy_kill_switches_are_not_market_regime_evidence():
    snapshot = SimpleNamespace(
        domains={
            "nfl": SimpleNamespace(kill_switch=False),
            "mlb": SimpleNamespace(kill_switch=False),
        }
    )
    assert CrossDomainCorrelator._compute_regime_alignment(snapshot) is None


def test_timestamp_zone_spelling_does_not_change_interval_identity():
    a, b = rows([100, 110, 132, 145.2]), rows([100, 120, 132, 158.4])
    for row in b:
        row["ts"] = row["ts"].replace("T00:00:00+00:00", "T01:00:00+01:00")
    report, _ = analyze(a, b)
    assert report["pnl_correlations"]["nfl:mlb"] == pytest.approx(-1)


def test_duplicate_snapshot_timestamp_cannot_create_extra_returns():
    a = rows([100, 110, 132, 145.2])
    a.insert(2, {**a[1], "equity_cents": 900})
    report, _ = analyze(a, rows([100, 120, 132, 158.4]))
    assert report["pnl_correlations"]["nfl:mlb"] is None
