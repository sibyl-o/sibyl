"""Tests for the equities Bayesian online-update subscriber + persistence."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np

from sibyl.domains.equities.bayesian_expert import EquitiesBayesianExpert
from sibyl.domains.equities.bayesian_update_subscriber import (
    EquitiesBayesianUpdateSubscriber,
)
from sibyl.learning.settlement_bus import SettlementEvent


def _make_expert() -> EquitiesBayesianExpert:
    rng = np.random.default_rng(42)
    return EquitiesBayesianExpert(
        model_type="stan_regime_switching",
        domain="equities",
        n_draws=50,
        feature_names=["vix", "yield_10y", "yield_2y", "yield_curve"],
        regime_coef_draws=[rng.standard_normal((50, 4)) * 0.5 for _ in range(2)],
        regime_intercept_draws=[rng.standard_normal(50) * 0.3 for _ in range(2)],
        transition_matrix=np.array([[0.95, 0.05], [0.08, 0.92]]),
    )


def _event(domain: str = "equities", outcome: bool = True, prob: float = 0.6) -> SettlementEvent:
    return SettlementEvent(
        contract_id="AAPL-EQ",
        predicted_prob=prob,
        outcome=outcome,
        realized_pnl_cents=50,
        side="buy",
        domain=domain,
        settled_at=datetime.now(UTC),
    )


class TestUpdateFires:
    def test_settlement_moves_regime_probs(self):
        expert = _make_expert()
        sub = EquitiesBayesianUpdateSubscriber(expert=expert)
        initial = expert.regime_probs.copy()
        sub.on_settlement(_event(outcome=True))
        assert not np.allclose(initial, expert.regime_probs)
        assert np.isclose(expert.regime_probs.sum(), 1.0)

    def test_ignores_other_domains(self):
        expert = _make_expert()
        sub = EquitiesBayesianUpdateSubscriber(expert=expert)
        initial = expert.regime_probs.copy()
        sub.on_settlement(_event(domain="nfl"))
        assert np.allclose(initial, expert.regime_probs)

    def test_unfitted_expert_is_noop(self):
        sub = EquitiesBayesianUpdateSubscriber(expert=EquitiesBayesianExpert())
        # Must not raise even though the expert is not fitted.
        sub.on_settlement(_event())

    def test_none_expert_is_noop(self):
        sub = EquitiesBayesianUpdateSubscriber(expert=None)
        sub.on_settlement(_event())


class TestPersistence:
    def test_persists_after_save_every(self, tmp_path):
        expert = _make_expert()
        sub = EquitiesBayesianUpdateSubscriber(expert=expert, save_dir=tmp_path, save_every=3)
        artifact = tmp_path / "posterior.json"
        # No save before the threshold.
        sub.on_settlement(_event())
        sub.on_settlement(_event())
        assert not artifact.exists()
        # Third update crosses save_every -> persisted.
        sub.on_settlement(_event())
        assert artifact.exists()

    def test_persisted_posterior_round_trips_regime_probs(self, tmp_path):
        expert = _make_expert()
        sub = EquitiesBayesianUpdateSubscriber(expert=expert, save_dir=tmp_path, save_every=1)
        sub.on_settlement(_event(outcome=True))
        # The reloaded expert must carry the evolved regime_probs, not the prior.
        reloaded = EquitiesBayesianExpert.load(tmp_path)
        assert np.allclose(reloaded.regime_probs, expert.regime_probs)

    def test_no_persistence_when_save_every_zero(self, tmp_path):
        expert = _make_expert()
        sub = EquitiesBayesianUpdateSubscriber(expert=expert, save_dir=tmp_path, save_every=0)
        for _ in range(5):
            sub.on_settlement(_event())
        assert not (tmp_path / "posterior.json").exists()

    def test_uses_expert_model_dir_when_no_save_dir(self, tmp_path):
        # load() sets model_dir; the subscriber should persist there by default.
        src = _make_expert()
        src.save(tmp_path)
        expert = EquitiesBayesianExpert.load(tmp_path)
        assert expert.model_dir == tmp_path
        sub = EquitiesBayesianUpdateSubscriber(expert=expert, save_every=1)
        before = (tmp_path / "posterior.json").read_text()
        sub.on_settlement(_event(outcome=False))
        after = (tmp_path / "posterior.json").read_text()
        assert before != after  # re-saved with evolved probs

    def test_persist_failure_is_failsoft(self, tmp_path):
        # A bad save target must not propagate out of the settlement handler.
        expert = _make_expert()
        sub = EquitiesBayesianUpdateSubscriber(
            expert=expert, save_dir=tmp_path / "nope" / "\x00bad", save_every=1
        )
        # Should swallow the save error and still have applied the update.
        initial = expert.regime_probs.copy()
        sub.on_settlement(_event())
        assert not np.allclose(initial, expert.regime_probs)
