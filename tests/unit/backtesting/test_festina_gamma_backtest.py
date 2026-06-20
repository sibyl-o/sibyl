"""Tests for the γ-comparison Festina allocator backtest.

The forward-return helper is monkeypatched (patched where `gamma_backtest`
imports it) so each test controls a synthetic, conviction-informative world.

IMPORTANT empirical finding (verified by probing the production allocator, see
the module docstring's "what γ actually does"): against this allocator's LINEAR
objective, γ=0 is the bang-bang vertex that already MAXIMIZES realized return in
a monotone-positive world — it concentrates capital in the highest-composite
names. γ>0 adds a convex `∝composite` anchor that SPREADS the book (more names,
lower HHI, conviction-tilted interior weights) — that is robustness/diversi-
fication, not raw-return maximization. So a faithful backtest should REPORT γ=0
as the return-winner in a clean monotone world (the verdict logic must say "keep
γ=0"), while still showing γ>0's structural effect (more held names, lower
concentration). These tests assert exactly that, plus the degenerate / empty
fail-soft paths and the per-ticker skip behavior.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.backtesting import festina_gamma_backtest as gbt
from sibyl.backtesting.festina_gamma_backtest import gamma_backtest
from sibyl.trading.festina.allocator import AllocatorConfig


class _DummyStore:
    """Stand-in price store — the monkeypatched fwd fn ignores it entirely."""

    def load_prices(self, ticker: str) -> object:  # pragma: no cover - never called
        raise AssertionError("load_prices should not be called when fwd is patched")


def _run(run_id: int, composites: dict[str, float]) -> dict:
    return {
        "run_id": run_id,
        "run_at": datetime(2026, 1, 1, tzinfo=UTC),
        "scores": {t: {"composite": c} for t, c in composites.items()},
    }


# Production-shaped config with allocator SLACK (max_position × max_positions =
# 0.30 × 10 = 3.0 > gross 1.0) so γ has interior room to tilt the held set.
_BASE = AllocatorConfig(
    max_position=0.30,
    max_positions=10,
    min_conviction=0.05,
    gross_exposure=1.0,
)


def _patch_fwd_from_map(monkeypatch, fwd_map: dict[str, float]) -> None:
    """Patch `excess_forward_return` to return fwd_map[ticker] (None if absent)."""

    def fake_fwd(store, ticker, benchmark, observed_at, horizon_days, *, max_slippage_days=5):
        return fwd_map.get(ticker)

    monkeypatch.setattr(gbt, "excess_forward_return", fake_fwd)


def test_gamma_tilts_book_and_backtest_reports_return_winner(monkeypatch):
    # Conviction-informative world: fwd is monotone in composite. The backtest must
    # (a) report a return for every γ, (b) show γ>0 SPREADING the book vs γ=0's
    # bang-bang (more names held, lower concentration), and (c) since the world is
    # monotone-positive, γ=0 is the return winner (lift_vs_zero ≤ 0 for γ>0).
    comps = {"AAA": 0.9, "BBB": 0.7, "CCC": 0.5, "DDD": 0.3, "EEE": 0.2}
    runs = [_run(1, comps), _run(2, comps), _run(3, comps)]
    _patch_fwd_from_map(monkeypatch, {t: c * 0.1 for t, c in comps.items()})

    summary = gamma_backtest(
        runs,
        _DummyStore(),
        gammas=[0.0, 100.0],
        base_config=_BASE,
        benchmark="SPY",
        horizon_days=90,
    )
    by_gamma = {r.gamma: r for r in summary.results}
    g0 = by_gamma[0.0]
    g100 = by_gamma[100.0]

    assert g0.n_runs == 3
    assert g100.n_runs == 3
    assert g0.mean_excess_return is not None
    assert g100.mean_excess_return is not None

    # γ>0 SPREADS: it holds at least as many names and is no more concentrated
    # (strictly less, here) than the bang-bang γ=0 book.
    assert g100.mean_n_held is not None and g0.mean_n_held is not None
    assert g100.mean_n_held >= g0.mean_n_held
    assert g100.mean_hhi is not None and g0.mean_hhi is not None
    assert g100.mean_hhi < g0.mean_hhi
    # γ>0's interior weights track conviction → higher dispersion than the
    # at-cap bang-bang vertex (which ties many names at the cap).
    assert g100.mean_weight_std is not None and g0.mean_weight_std is not None
    assert g100.mean_weight_std > g0.mean_weight_std

    # Monotone-positive world → γ=0 bang-bang maximizes realized return, so γ>0
    # does NOT beat it. The backtest faithfully reports a non-positive lift.
    assert g100.lift_vs_zero is not None and g100.lift_vs_zero <= 1e-9
    # γ=0 row is the baseline: lift 0, hit-rate None.
    assert g0.lift_vs_zero == 0.0
    assert g0.hit_rate_vs_zero is None
    # Paired hit-rate is well-defined (every run scored under both γ).
    assert g100.hit_rate_vs_zero is not None


def test_degenerate_equal_composites_no_effect(monkeypatch):
    # All composites equal → conviction-proportional target IS equal-weight, so γ
    # has ~no effect: lift ≈ 0 and weight-std barely moves.
    runs = [
        _run(1, {"AAA": 0.5, "BBB": 0.5, "CCC": 0.5, "DDD": 0.5}),
        _run(2, {"AAA": 0.5, "BBB": 0.5, "CCC": 0.5, "DDD": 0.5}),
    ]
    # Distinct forward returns per ticker (so the portfolio return is well-defined)
    # but composites are identical → γ can't tilt anything.
    _patch_fwd_from_map(monkeypatch, {"AAA": 0.10, "BBB": -0.02, "CCC": 0.05, "DDD": -0.07})

    summary = gamma_backtest(
        runs,
        _DummyStore(),
        gammas=[0.0, 50.0],
        base_config=_BASE,
        benchmark="SPY",
        horizon_days=90,
    )
    by_gamma = {r.gamma: r for r in summary.results}
    g0 = by_gamma[0.0]
    g50 = by_gamma[50.0]

    assert g50.lift_vs_zero is not None
    assert abs(g50.lift_vs_zero) < 1e-6
    assert g50.mean_weight_std is not None and g0.mean_weight_std is not None
    assert abs(g50.mean_weight_std - g0.mean_weight_std) < 1e-6


def test_empty_runs_no_crash(monkeypatch):
    _patch_fwd_from_map(monkeypatch, {})
    summary = gamma_backtest(
        [],
        _DummyStore(),
        gammas=[0.0, 100.0],
        base_config=_BASE,
    )
    assert summary.gammas == [0.0, 100.0]
    assert len(summary.results) == 2
    for r in summary.results:
        assert r.n_runs == 0
        assert r.mean_excess_return is None
        assert r.mean_n_held is None


def test_run_with_under_two_fwd_returns_skipped(monkeypatch):
    # Run has 3 scored tickers but only ONE has a forward return → run skipped
    # entirely (cross-sectional comparison needs ≥2).
    runs = [_run(1, {"AAA": 0.9, "BBB": 0.5, "CCC": 0.2})]
    _patch_fwd_from_map(monkeypatch, {"AAA": 0.09})  # only AAA has a fwd return

    summary = gamma_backtest(
        runs,
        _DummyStore(),
        gammas=[0.0, 100.0],
        base_config=_BASE,
    )
    for r in summary.results:
        assert r.n_runs == 0


def test_per_ticker_fwd_exception_is_skipped(monkeypatch):
    # A ticker whose fwd raises is skipped, not fatal; the rest of the run scores.
    runs = [_run(1, {"AAA": 0.9, "BBB": 0.5, "CCC": 0.2})]

    def fake_fwd(store, ticker, benchmark, observed_at, horizon_days, *, max_slippage_days=5):
        if ticker == "CCC":
            raise RuntimeError("delisted")
        return {"AAA": 0.09, "BBB": 0.05}[ticker]

    monkeypatch.setattr(gbt, "excess_forward_return", fake_fwd)

    summary = gamma_backtest(
        runs,
        _DummyStore(),
        gammas=[0.0, 100.0],
        base_config=_BASE,
    )
    by_gamma = {r.gamma: r for r in summary.results}
    assert by_gamma[0.0].n_runs == 1  # 2 tickers with fwd returns → run scored
    assert by_gamma[100.0].n_runs == 1


def test_missing_composite_ticker_skipped(monkeypatch):
    # A None composite is dropped from the score set; remaining 2 still score.
    runs = [
        {
            "run_id": 1,
            "run_at": datetime(2026, 1, 1, tzinfo=UTC),
            "scores": {
                "AAA": {"composite": 0.9},
                "BBB": {"composite": 0.5},
                "CCC": {"composite": None},
            },
        }
    ]
    _patch_fwd_from_map(monkeypatch, {"AAA": 0.09, "BBB": 0.05, "CCC": 0.02})

    summary = gamma_backtest(
        runs,
        _DummyStore(),
        gammas=[0.0],
        base_config=_BASE,
    )
    assert summary.results[0].n_runs == 1


def test_aggregate_lift_and_hit_rate_paired():
    # Drive _aggregate directly with synthetic per-(run, γ) records so the
    # positive-lift / FLIP path is exercised (it can't arise in a monotone fwd
    # world against the bang-bang baseline, but the aggregation must compute it
    # correctly when a real run history produces it).
    g0 = [
        gbt._PerRunGamma(port_excess=0.01, weight_std=0.0, hhi=0.5, n_held=2),
        gbt._PerRunGamma(port_excess=0.02, weight_std=0.0, hhi=0.5, n_held=2),
        gbt._PerRunGamma(port_excess=0.03, weight_std=0.0, hhi=0.5, n_held=2),
    ]
    gpos = [
        gbt._PerRunGamma(port_excess=0.04, weight_std=0.1, hhi=0.3, n_held=4),
        gbt._PerRunGamma(port_excess=0.05, weight_std=0.1, hhi=0.3, n_held=4),
        gbt._PerRunGamma(port_excess=0.01, weight_std=0.1, hhi=0.3, n_held=4),
    ]
    results = gbt._aggregate([0.0, 100.0], {0: g0, 1: gpos}, zero_idx=0)
    by_gamma = {r.gamma: r for r in results}
    base = by_gamma[0.0]
    pos = by_gamma[100.0]

    # baseline mean = 0.02, γ100 mean = 0.0333... → positive lift.
    assert base.lift_vs_zero == 0.0
    assert base.hit_rate_vs_zero is None
    assert pos.lift_vs_zero is not None and pos.lift_vs_zero == pytest.approx(0.013333, abs=1e-5)
    # Paired: γ100 beats γ0 on runs 1 (0.04>0.01) and 2 (0.05>0.02), loses run 3
    # (0.01<0.03) → 2/3.
    assert pos.hit_rate_vs_zero == pytest.approx(2 / 3, abs=1e-9)


def test_aggregate_hit_rate_skips_runs_missing_a_side():
    # A run where one side has no portfolio excess is dropped from the paired
    # denominator (not counted as a loss).
    g0 = [
        gbt._PerRunGamma(port_excess=0.01, weight_std=0.0, hhi=0.5, n_held=2),
        gbt._PerRunGamma(port_excess=None, weight_std=0.0, hhi=0.0, n_held=0),
    ]
    gpos = [
        gbt._PerRunGamma(port_excess=0.05, weight_std=0.1, hhi=0.3, n_held=3),
        gbt._PerRunGamma(port_excess=0.02, weight_std=0.1, hhi=0.3, n_held=3),
    ]
    results = gbt._aggregate([0.0, 100.0], {0: g0, 1: gpos}, zero_idx=0)
    pos = {r.gamma: r for r in results}[100.0]
    # Only run 0 is paired (both have a value) → γ100 wins it → 1/1.
    assert pos.hit_rate_vs_zero == pytest.approx(1.0)


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
