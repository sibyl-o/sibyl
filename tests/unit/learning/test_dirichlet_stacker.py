"""Tests for DirichletStacker — responsibility-weighted expert combination."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.learning.dirichlet_stacker import DirichletStacker, ShiftAwareDirichletStacker
from sibyl.learning.settlement_bus import SettlementEvent


def _make_event(
    contract_id: str = "C1",
    outcome: bool = True,
    predicted_prob: float = 0.7,
) -> SettlementEvent:
    return SettlementEvent(
        contract_id=contract_id,
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=10 if outcome else -10,
        side="yes",
        domain="crypto",
        settled_at=datetime(2026, 1, 15, tzinfo=UTC),
    )


# -- Init -----------------------------------------------------------------


class TestInit:
    def test_default_expert_names(self):
        s = DirichletStacker()
        assert s._expert_names == ["ml", "bs"]

    def test_custom_names(self):
        s = DirichletStacker(expert_names=["a", "b", "c"])
        assert s._expert_names == ["a", "b", "c"]

    def test_initial_alphas(self):
        s = DirichletStacker(prior_alpha=2.0)
        assert all(v == 2.0 for v in s._alphas.values())


# -- Weights --------------------------------------------------------------


class TestWeights:
    def test_uniform_initially(self):
        s = DirichletStacker()
        w = s.weights()
        assert abs(w["ml"] - 0.5) < 1e-10
        assert abs(w["bs"] - 0.5) < 1e-10

    def test_sum_to_one(self):
        s = DirichletStacker(expert_names=["a", "b", "c"])
        w = s.weights()
        assert abs(sum(w.values()) - 1.0) < 1e-10

    def test_reflect_alphas(self):
        s = DirichletStacker()
        s._alphas["ml"] = 3.0
        s._alphas["bs"] = 1.0
        w = s.weights()
        assert abs(w["ml"] - 0.75) < 1e-10
        assert abs(w["bs"] - 0.25) < 1e-10


# -- Combine --------------------------------------------------------------


class TestCombine:
    def test_uniform_averages(self):
        s = DirichletStacker()
        result = s.combine({"ml": 0.8, "bs": 0.6}, "C1")
        assert abs(result - 0.7) < 1e-10

    def test_caches_predictions(self):
        s = DirichletStacker()
        s.combine({"ml": 0.8, "bs": 0.6}, "C1")
        assert "C1" in s._cache
        assert s._cache["C1"]["ml"] == 0.8
        assert s._cache["C1"]["bs"] == 0.6

    def test_clamps_output(self):
        s = DirichletStacker()
        # Make ML weight very high, give it 0.001
        s._alphas["ml"] = 100.0
        s._alphas["bs"] = 0.01
        result = s.combine({"ml": 0.001, "bs": 0.001}, "C1")
        assert result >= 0.01
        assert result <= 0.99

    def test_unknown_expert_skipped(self):
        s = DirichletStacker(expert_names=["ml", "bs"])
        result = s.combine({"ml": 0.8, "unknown": 0.1}, "C1")
        # Only ml contributes
        assert abs(result - 0.8) < 1e-10

    def test_empty_returns_half(self):
        s = DirichletStacker()
        result = s.combine({}, "C1")
        assert result == 0.5

    def test_cache_eviction(self):
        s = DirichletStacker(cache_size=3)
        s.combine({"ml": 0.5, "bs": 0.5}, "C1")
        s.combine({"ml": 0.5, "bs": 0.5}, "C2")
        s.combine({"ml": 0.5, "bs": 0.5}, "C3")
        s.combine({"ml": 0.5, "bs": 0.5}, "C4")
        # C1 should have been evicted
        assert "C1" not in s._cache
        assert "C4" in s._cache
        assert len(s._cache) == 3


# -- OnSettlement ---------------------------------------------------------


class TestOnSettlement:
    def test_updates_alphas_on_win(self):
        s = DirichletStacker()
        s.combine({"ml": 0.9, "bs": 0.3}, "C1")
        initial_ml = s._alphas["ml"]
        initial_bs = s._alphas["bs"]
        s.on_settlement(_make_event("C1", outcome=True))
        # ML predicted 0.9 for a win — should get more credit
        assert s._alphas["ml"] > initial_ml
        assert s._alphas["bs"] > initial_bs
        # ML should get MORE credit than BS for a win it predicted well
        ml_delta = s._alphas["ml"] - initial_ml
        bs_delta = s._alphas["bs"] - initial_bs
        assert ml_delta > bs_delta

    def test_updates_on_loss(self):
        s = DirichletStacker()
        s.combine({"ml": 0.9, "bs": 0.3}, "C1")
        s.on_settlement(_make_event("C1", outcome=False))
        # BS predicted 0.3 — for a loss (outcome=0), 1-0.3=0.7 likelihood
        # ML predicted 0.9 — for a loss, 1-0.9=0.1 likelihood
        # BS should get more credit for predicting the loss
        w = s.weights()
        assert w["bs"] > w["ml"]

    def test_removes_from_cache(self):
        s = DirichletStacker()
        s.combine({"ml": 0.7, "bs": 0.5}, "C1")
        assert "C1" in s._cache
        s.on_settlement(_make_event("C1", outcome=True))
        assert "C1" not in s._cache

    def test_unknown_contract_noop(self):
        s = DirichletStacker()
        initial_alphas = dict(s._alphas)
        s.on_settlement(_make_event("UNKNOWN", outcome=True))
        assert s._alphas == initial_alphas

    def test_n_updates_increments(self):
        s = DirichletStacker()
        assert s.n_updates == 0
        s.combine({"ml": 0.7, "bs": 0.5}, "C1")
        s.on_settlement(_make_event("C1", outcome=True))
        assert s.n_updates == 1

    def test_ml_dominant_when_accurate(self):
        """After many wins predicted well by ML, ML weight dominates."""
        s = DirichletStacker()
        for i in range(50):
            cid = f"C{i}"
            s.combine({"ml": 0.9, "bs": 0.5}, cid)
            s.on_settlement(_make_event(cid, outcome=True))
        w = s.weights()
        assert w["ml"] > 0.6


# -- Fit ------------------------------------------------------------------


class TestFit:
    def test_sets_fitted(self):
        s = DirichletStacker()
        assert not s.fitted
        s.fit({"ml": [0.8, 0.3], "bs": [0.5, 0.5]}, [1, 0])
        assert s.fitted

    def test_rejects_empty(self):
        s = DirichletStacker()
        with pytest.raises(ValueError, match="must not be empty"):
            s.fit({"ml": [], "bs": []}, [])

    def test_favors_accurate_expert(self):
        """ML is always right, BS always at 0.5 → ML gets more weight."""
        s = DirichletStacker()
        ml_preds = [0.9] * 50 + [0.1] * 50
        bs_preds = [0.5] * 100
        labels = [1] * 50 + [0] * 50
        s.fit({"ml": ml_preds, "bs": bs_preds}, labels)
        w = s.weights()
        assert w["ml"] > w["bs"]

    def test_equal_experts(self):
        """Same predictions → weights stay roughly equal."""
        s = DirichletStacker()
        preds = [0.7, 0.3, 0.8, 0.2]
        labels = [1, 0, 1, 0]
        s.fit({"ml": preds, "bs": preds}, labels)
        w = s.weights()
        assert abs(w["ml"] - w["bs"]) < 0.05


# -- Persistence ----------------------------------------------------------


class TestPersistence:
    def test_roundtrip(self, tmp_path: Path):
        s = DirichletStacker()
        s.fit({"ml": [0.9, 0.1], "bs": [0.5, 0.5]}, [1, 0])
        path = tmp_path / "stacker.json"
        s.save(path)
        loaded = DirichletStacker.load(path)
        assert loaded._alphas == s._alphas
        assert loaded._expert_names == s._expert_names
        assert loaded.n_updates == s.n_updates

    def test_valid_json(self, tmp_path: Path):
        s = DirichletStacker()
        path = tmp_path / "stacker.json"
        s.save(path)
        data = json.loads(path.read_text())
        assert "alphas" in data
        assert "expert_names" in data
        assert "eta" in data

    def test_loaded_is_fitted(self, tmp_path: Path):
        s = DirichletStacker()
        s.fit({"ml": [0.8], "bs": [0.5]}, [1])
        path = tmp_path / "stacker.json"
        s.save(path)
        loaded = DirichletStacker.load(path)
        assert loaded.fitted

    def test_cache_not_persisted(self, tmp_path: Path):
        s = DirichletStacker()
        s.combine({"ml": 0.8, "bs": 0.6}, "C1")
        path = tmp_path / "stacker.json"
        s.save(path)
        loaded = DirichletStacker.load(path)
        assert len(loaded._cache) == 0


# -- Edge Cases -----------------------------------------------------------


class TestEdgeCases:
    def test_extreme_probs(self):
        s = DirichletStacker()
        result = s.combine({"ml": 0.999, "bs": 0.001}, "C1")
        assert 0.01 <= result <= 0.99

    def test_zero_density(self):
        """If an expert gives 0.0 for a win, it still doesn't crash."""
        s = DirichletStacker()
        s.combine({"ml": 0.0, "bs": 1.0}, "C1")
        # Should not raise
        s.on_settlement(_make_event("C1", outcome=True))

    def test_eta_zero(self):
        """With eta=0, alphas should not change on settlement."""
        s = DirichletStacker(eta=0.0)
        s.combine({"ml": 0.9, "bs": 0.3}, "C1")
        initial = dict(s._alphas)
        s.on_settlement(_make_event("C1", outcome=True))
        assert s._alphas == initial

    def test_single_expert(self):
        s = DirichletStacker(expert_names=["only"])
        w = s.weights()
        assert abs(w["only"] - 1.0) < 1e-10
        result = s.combine({"only": 0.75}, "C1")
        assert abs(result - 0.75) < 1e-10


# ============================================================
# Consensus Filter Tests
# ============================================================


class TestConsensusFilter:
    """Tests for the DirichletStacker consensus gate."""

    def test_2_expert_full_agreement(self):
        """Both experts agree on YES → agreement = 1.0, not rejected."""
        s = DirichletStacker(expert_names=["ml", "bs"])
        probs = {"ml": 0.7, "bs": 0.8}
        filtered, ratio, rejected = s.consensus_filter(probs, min_agreement=0.6)
        assert ratio == 1.0
        assert not rejected
        assert filtered == probs

    def test_2_expert_disagreement(self):
        """Experts disagree on direction → agreement = 0.5, rejected at 0.6."""
        s = DirichletStacker(expert_names=["ml", "bs"])
        probs = {"ml": 0.7, "bs": 0.3}  # ml=YES, bs=NO
        filtered, ratio, rejected = s.consensus_filter(probs, min_agreement=0.6)
        assert ratio == 0.5
        assert rejected
        assert filtered == {}

    def test_5_expert_scenarios(self):
        """5 experts with varying agreement levels."""
        experts = ["ml", "bs", "tft", "chronos", "mamba"]
        s = DirichletStacker(expert_names=experts)

        # 4/5 agree YES → 0.8 agreement
        probs = {"ml": 0.7, "bs": 0.6, "tft": 0.8, "chronos": 0.3, "mamba": 0.9}
        _, ratio, rejected = s.consensus_filter(probs, min_agreement=0.6)
        assert ratio == 0.8
        assert not rejected

        # 3/5 agree → 0.6, exactly at threshold
        probs = {"ml": 0.7, "bs": 0.3, "tft": 0.8, "chronos": 0.3, "mamba": 0.9}
        _, ratio, rejected = s.consensus_filter(probs, min_agreement=0.6)
        assert ratio == 0.6
        assert not rejected

        # 2/5 agree YES (3 say NO) → 0.6, passes since majority is 3/5
        probs = {"ml": 0.7, "bs": 0.3, "tft": 0.4, "chronos": 0.3, "mamba": 0.9}
        _, ratio, rejected = s.consensus_filter(probs, min_agreement=0.6)
        assert ratio == 0.6
        assert not rejected

    def test_12_expert_high_threshold(self):
        """12-expert scenario (full Dirichlet stack) with high threshold."""
        experts = [
            "ml",
            "bs",
            "options",
            "tabpfn",
            "tft",
            "chronos_lite",
            "patch_tst",
            "mamba",
            "itransformer",
            "kan",
            "wavenet",
            "bayesian",
        ]
        s = DirichletStacker(expert_names=experts)

        # 10/12 agree YES → 0.833
        probs = {e: 0.7 for e in experts[:10]}
        probs.update({e: 0.3 for e in experts[10:]})
        _, ratio, rejected = s.consensus_filter(probs, min_agreement=0.8)
        assert abs(ratio - 10 / 12) < 1e-10
        assert ratio > 0.8
        assert not rejected

        # 9/12 agree → 0.75 < 0.8 → rejected
        probs = {e: 0.7 for e in experts[:9]}
        probs.update({e: 0.3 for e in experts[9:]})
        _, ratio, rejected = s.consensus_filter(probs, min_agreement=0.8)
        assert abs(ratio - 9 / 12) < 1e-10
        assert rejected

    def test_disabled_when_threshold_zero(self):
        """min_agreement=0.0 disables filtering entirely."""
        s = DirichletStacker(expert_names=["ml", "bs"])
        probs = {"ml": 0.7, "bs": 0.3}
        filtered, ratio, rejected = s.consensus_filter(probs, min_agreement=0.0)
        assert not rejected
        assert ratio == 1.0
        assert filtered == probs

    def test_single_expert_always_passes(self):
        """Single contributing expert always passes consensus."""
        s = DirichletStacker(expert_names=["ml", "bs"])
        probs = {"ml": 0.7}
        filtered, ratio, rejected = s.consensus_filter(probs, min_agreement=0.9)
        assert not rejected
        assert ratio == 1.0

    def test_unknown_experts_ignored(self):
        """Experts not in the stacker's list are ignored."""
        s = DirichletStacker(expert_names=["ml", "bs"])
        probs = {"ml": 0.7, "bs": 0.3, "unknown": 0.9}
        _, ratio, rejected = s.consensus_filter(probs, min_agreement=0.6)
        # Only ml and bs count → 1/2 agree = 0.5 < 0.6
        assert ratio == 0.5
        assert rejected

    def test_all_exactly_at_half(self):
        """Experts at exactly 0.5 count as NO direction (p > 0.5 = YES)."""
        s = DirichletStacker(expert_names=["a", "b", "c"])
        probs = {"a": 0.5, "b": 0.5, "c": 0.7}
        _, ratio, _ = s.consensus_filter(probs, min_agreement=0.5)
        # a,b = NO, c = YES → majority=NO(2/3) = 0.667
        assert abs(ratio - 2 / 3) < 1e-10


# ============================================================
# ShiftAwareDirichletStacker Tests
# ============================================================


class TestShiftAwareInit:
    def test_inherits_dirichlet(self):
        s = ShiftAwareDirichletStacker(expert_names=["ml", "bs", "bayesian"])
        assert isinstance(s, DirichletStacker)
        assert s._expert_names == ["ml", "bs", "bayesian"]

    def test_default_params(self):
        s = ShiftAwareDirichletStacker()
        assert s._bayesian_idx is None
        assert s._drift_boost == 2.0
        assert s._drift_dampen == 0.5


class TestShiftAwareCombine:
    def test_normal_mode_delegates_to_super(self):
        """No drift → same result as base DirichletStacker."""
        experts = ["ml", "bs", "bayesian"]
        base = DirichletStacker(expert_names=experts)
        shift = ShiftAwareDirichletStacker(expert_names=experts, bayesian_idx=2)
        probs = {"ml": 0.8, "bs": 0.6, "bayesian": 0.7}
        base_result = base.combine(probs, "C1")
        shift_result = shift.combine(probs, "C1", is_drifting=False)
        assert abs(base_result - shift_result) < 1e-10

    def test_drift_boosts_bayesian(self):
        """Drift mode increases Bayesian expert's influence."""
        experts = ["ml", "bs", "bayesian"]
        s = ShiftAwareDirichletStacker(expert_names=experts, bayesian_idx=2)
        probs = {"ml": 0.3, "bs": 0.3, "bayesian": 0.9}
        normal = s.combine(probs, "C1", is_drifting=False)
        # Reset cache for a clean second combine
        s._cache.clear()
        drift = s.combine(probs, "C2", is_drifting=True)
        # With bayesian at 0.9 and ml/bs at 0.3, boosting bayesian
        # should pull the combined probability higher
        assert drift > normal

    def test_no_bayesian_idx_noop_during_drift(self):
        """Without bayesian_idx, drift mode is a no-op."""
        s = ShiftAwareDirichletStacker(expert_names=["ml", "bs"])
        probs = {"ml": 0.8, "bs": 0.6}
        normal = s.combine(probs, "C1", is_drifting=False)
        s._cache.clear()
        drift = s.combine(probs, "C2", is_drifting=True)
        assert abs(normal - drift) < 1e-10

    def test_custom_boost_dampen(self):
        """Custom drift_boost/drift_dampen are respected."""
        experts = ["ml", "bayesian"]
        s = ShiftAwareDirichletStacker(
            expert_names=experts,
            bayesian_idx=1,
            drift_boost=5.0,
            drift_dampen=0.1,
        )
        probs = {"ml": 0.3, "bayesian": 0.9}
        drift = s.combine(probs, "C1", is_drifting=True)
        # With extreme boost (5x bayesian, 0.1x ml), result ≈ bayesian prob
        assert drift > 0.8

    def test_caches_during_drift(self):
        """Drift mode still caches predictions for settlement."""
        experts = ["ml", "bs", "bayesian"]
        s = ShiftAwareDirichletStacker(expert_names=experts, bayesian_idx=2)
        probs = {"ml": 0.8, "bs": 0.6, "bayesian": 0.7}
        s.combine(probs, "C1", is_drifting=True)
        assert "C1" in s._cache

    def test_drift_settlement_still_works(self):
        """Settlement updates work correctly after drift-mode combine."""
        experts = ["ml", "bs", "bayesian"]
        s = ShiftAwareDirichletStacker(expert_names=experts, bayesian_idx=2)
        probs = {"ml": 0.9, "bs": 0.5, "bayesian": 0.8}
        s.combine(probs, "C1", is_drifting=True)
        initial_ml = s._alphas["ml"]
        s.on_settlement(_make_event("C1", outcome=True))
        # Settlement should update alphas normally
        assert s._alphas["ml"] > initial_ml

    def test_clamps_output(self):
        """Drift mode output is clamped to [0.01, 0.99]."""
        experts = ["ml", "bayesian"]
        s = ShiftAwareDirichletStacker(
            expert_names=experts,
            bayesian_idx=1,
            drift_boost=100.0,
            drift_dampen=0.001,
        )
        result = s.combine({"ml": 0.001, "bayesian": 0.999}, "C1", is_drifting=True)
        assert 0.01 <= result <= 0.99

    def test_empty_probs_returns_half(self):
        """Empty expert_probs returns 0.5 even during drift."""
        s = ShiftAwareDirichletStacker(expert_names=["ml", "bs"], bayesian_idx=1)
        result = s.combine({}, "C1", is_drifting=True)
        assert result == 0.5
