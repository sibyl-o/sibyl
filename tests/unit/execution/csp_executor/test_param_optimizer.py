"""Tests for the Bayesian promote-gate param optimizer (Move 4b)."""

from __future__ import annotations

import pytest

from sibyl.execution.csp_executor.param_optimizer import (
    outcomes_from_trades,
    posterior,
    prob_beats,
    recommend,
    recommend_by_regime,
)


def _series(mean: float, spread: float, n: int) -> list[float]:
    """n values centred on `mean` with ± `spread` alternation (mean exact, nonzero var)."""
    return [mean + (spread if i % 2 == 0 else -spread) for i in range(n)]


def test_posterior_mean_and_stderr():
    p = posterior("A", _series(100.0, 10.0, 50))
    assert p.n == 50
    assert p.mean == pytest.approx(100.0)
    assert p.std_err > 0


def test_posterior_single_obs_has_infinite_stderr():
    p = posterior("A", [42.0])
    assert p.n == 1 and p.std_err == float("inf")


def test_prob_beats_clear_winner_and_tie():
    a = posterior("A", _series(100.0, 5.0, 50))
    b = posterior("B", _series(0.0, 5.0, 50))
    assert prob_beats(a, b) > 0.99
    assert prob_beats(b, a) < 0.01
    assert prob_beats(a, a) == pytest.approx(0.5, abs=0.01)


def test_recommend_promotes_clear_better_challenger():
    out = {"incumbent": _series(0.0, 5.0, 50), "challenger": _series(100.0, 5.0, 50)}
    rec = recommend(out, incumbent="incumbent", min_trades=30)
    assert rec.best == "challenger"
    assert rec.promote is True
    assert rec.prob_best_beats_incumbent > 0.85


def test_recommend_holds_when_improvement_uncertain():
    # +10 mean but huge spread → P(improve) well below 0.85
    out = {"incumbent": _series(0.0, 100.0, 50), "challenger": _series(10.0, 100.0, 50)}
    rec = recommend(out, incumbent="incumbent", min_trades=30)
    assert rec.promote is False
    assert rec.prob_best_beats_incumbent < 0.85


def test_recommend_holds_when_challenger_under_sampled():
    out = {"incumbent": _series(0.0, 5.0, 50), "challenger": _series(100.0, 5.0, 10)}
    rec = recommend(out, incumbent="incumbent", min_trades=30)
    assert rec.promote is False
    assert "min_trades" in rec.reason or "≥" in rec.reason


def test_recommend_holds_when_incumbent_under_sampled():
    # challenger clears the floor, incumbent does not → can't dethrone
    out = {"incumbent": _series(0.0, 5.0, 10), "challenger": _series(100.0, 5.0, 50)}
    rec = recommend(out, incumbent="incumbent", min_trades=30)
    assert rec.promote is False


def test_recommend_holds_when_incumbent_better():
    out = {"incumbent": _series(100.0, 5.0, 50), "challenger": _series(0.0, 5.0, 50)}
    rec = recommend(out, incumbent="incumbent", min_trades=30)
    assert rec.promote is False


def test_recommend_no_incumbent_data():
    rec = recommend({"challenger": _series(100.0, 5.0, 50)}, incumbent="incumbent")
    assert rec.promote is False
    assert "no data" in rec.reason


def test_outcomes_from_trades_groups_by_regime_and_config():
    trades = [
        {"cfg": "A", "regime": "lowvol", "pnl": 100},
        {"cfg": "A", "regime": "lowvol", "pnl": 50},
        {"cfg": "B", "regime": "highvol", "pnl": -20},
    ]
    grouped = outcomes_from_trades(
        trades,
        config_of=lambda t: t["cfg"],
        value_of=lambda t: t["pnl"],
        regime_of=lambda t: t["regime"],
    )
    assert grouped["lowvol"]["A"] == [100, 50]
    assert grouped["highvol"]["B"] == [-20]


def test_recommend_by_regime_runs_per_bucket():
    by_regime = {
        "lowvol": {"incumbent": _series(0.0, 5.0, 50), "challenger": _series(100.0, 5.0, 50)},
        "highvol": {"incumbent": _series(0.0, 5.0, 50), "challenger": _series(-50.0, 5.0, 50)},
    }
    recs = recommend_by_regime(by_regime, incumbent="incumbent", min_trades=30)
    assert recs["lowvol"].promote is True  # challenger wins in low-vol
    assert recs["highvol"].promote is False  # challenger loses in high-vol
