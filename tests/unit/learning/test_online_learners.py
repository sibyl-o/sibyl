"""Tests for src/sibyl/learning/online_learners.py (Phase 4a).

Coverage targets:
- Mini-batch buffering: samples accumulate, flush at N
- ``observe`` rejects malformed inputs without raising
- ``predict`` returns 0.0 before first flush, then a learned residual
- ``state_dict`` round-trips weights via ``load_state_dict``
- River PARegressor produces meaningful residuals on a noisy linear target
"""

from __future__ import annotations

import math

import pytest

from sibyl.learning.online_learners import (
    DEFAULT_MINI_BATCH_N,
    LearnerStats,
    RiverPassiveAggressiveLearner,
    StreamingResidualLearner,
)


def _safe_river_import_or_skip():
    """Skip the test if river isn't installed (CI environment without ML deps)."""
    try:
        import river  # noqa: F401 — import-only check
    except ImportError:
        pytest.skip("river not installed in this environment")


class TestLearnerStats:
    def test_default_state(self):
        s = LearnerStats(domain="equities")
        assert s.samples_seen == 0
        assert s.flushes == 0
        assert s.last_target is None
        assert s.last_pred is None
        assert s.domain == "equities"


class TestObserveBuffering:
    def test_flushes_at_mini_batch_n(self):
        """observe() flushes the buffer after exactly mini_batch_n samples."""
        _safe_river_import_or_skip()
        learner = RiverPassiveAggressiveLearner(domain="t", mini_batch_n=3)
        # 2 samples → no flush
        learner.observe({"x": 1.0}, 0.5)
        learner.observe({"x": 2.0}, 0.4)
        assert learner.stats.flushes == 0
        assert learner.stats.samples_seen == 2
        # 3rd sample triggers flush
        learner.observe({"x": 3.0}, 0.3)
        assert learner.stats.flushes == 1
        assert learner.stats.samples_seen == 3
        # Buffer is empty after flush — next 2 samples queue back up
        learner.observe({"x": 4.0}, 0.2)
        learner.observe({"x": 5.0}, 0.1)
        assert learner.stats.flushes == 1
        # Sixth sample triggers flush #2
        learner.observe({"x": 6.0}, 0.0)
        assert learner.stats.flushes == 2

    def test_rejects_non_numeric_features(self):
        """observe() drops samples with str/None feature values without raising."""
        _safe_river_import_or_skip()
        learner = RiverPassiveAggressiveLearner(domain="t", mini_batch_n=2)
        learner.observe({"x": "not-a-number"}, 0.5)  # type: ignore[dict-item]
        assert learner.stats.samples_seen == 0
        learner.observe({"x": 1.0}, 0.5)
        assert learner.stats.samples_seen == 1

    def test_rejects_non_numeric_target(self):
        """observe() drops samples with non-numeric target without raising."""
        _safe_river_import_or_skip()
        learner = RiverPassiveAggressiveLearner(domain="t", mini_batch_n=2)
        learner.observe({"x": 1.0}, "wat")  # type: ignore[arg-type]
        assert learner.stats.samples_seen == 0

    def test_partial_fit_failure_does_not_break_observe(self, monkeypatch):
        """Even if the underlying learner raises, observe() never propagates."""
        _safe_river_import_or_skip()
        learner = RiverPassiveAggressiveLearner(domain="t", mini_batch_n=2)

        def _boom(_batch):
            raise RuntimeError("synthetic")

        monkeypatch.setattr(learner, "_partial_fit_batch", _boom)
        learner.observe({"x": 1.0}, 0.5)
        learner.observe({"x": 2.0}, 0.5)
        # No exception — buffer cleared, flush not counted
        assert learner.stats.flushes == 0
        assert learner._buffer == []


class TestPredict:
    def test_returns_zero_before_first_flush(self):
        """A fresh learner predicts 0.0 — we don't extrapolate from no data."""
        _safe_river_import_or_skip()
        learner = RiverPassiveAggressiveLearner(domain="t", mini_batch_n=5)
        assert learner.predict({"x": 1.0}) == 0.0

    def test_learns_meaningful_residual_on_noisy_linear(self):
        """End-to-end: feed a noisy linear target, expect predict() to track it."""
        _safe_river_import_or_skip()
        rng_seed = 42
        # river PARegressor is deterministic given input order, but use a
        # seeded RNG for the noisy target.
        import random

        rng = random.Random(rng_seed)
        learner = RiverPassiveAggressiveLearner(domain="t", mini_batch_n=5, C=0.5)
        # Target = 2 * x + small noise
        for _ in range(50):
            x = rng.uniform(-1.0, 1.0)
            y = 2.0 * x + rng.gauss(0.0, 0.05)
            learner.observe({"x": x}, y)
        # After 50 samples (10 flushes), predict at x=1.0 should be in
        # the right region. PA isn't OLS — the C=0.5 hinge can let the
        # weight overshoot when targets are aggressive. Looser bound:
        # we just want to confirm the learner is moving toward the
        # signal direction (not zero, not negative).
        pred = learner.predict({"x": 1.0})
        assert pred > 1.0, f"expected positive correlation with x; got {pred}"
        assert pred < 4.0, f"expected within reasonable scale of target=2; got {pred}"


class TestStateDictRoundtrip:
    def test_state_dict_keys(self):
        _safe_river_import_or_skip()
        learner = RiverPassiveAggressiveLearner(domain="t", mini_batch_n=3, C=0.05)
        learner.observe({"a": 1.0, "b": 2.0}, 0.5)
        learner.observe({"a": 1.5, "b": 2.5}, 0.6)
        learner.observe({"a": 2.0, "b": 3.0}, 0.7)
        state = learner.state_dict()
        assert state["algo"] == "PARegressor"
        assert state["C"] == 0.05
        assert "weights" in state
        assert isinstance(state["weights"], dict)
        assert state["samples_seen"] == 3
        assert state["flushes"] == 1

    @pytest.mark.parametrize("C", [0.01, 0.05, 0.1, 1.0])
    def test_round_trip_preserves_predictions(self, C):
        """Save → restore → predict should give the same value across C values.

        Catches future regressions in load_state_dict (e.g. river renames
        the internal weight container, plain-dict overwrite breaks).
        """
        _safe_river_import_or_skip()
        original = RiverPassiveAggressiveLearner(domain="t", mini_batch_n=2, C=C)
        # Train on a few samples to get non-trivial weights.
        for x in [0.1, 0.3, 0.5, 0.7, 0.9, 1.1, 1.3, 1.5]:
            original.observe({"f1": x, "f2": x * 2}, x * 0.3)
        original_pred = original.predict({"f1": 0.42, "f2": 0.84})

        # Round-trip the state into a fresh learner.
        state = original.state_dict()
        restored = RiverPassiveAggressiveLearner(domain="t", mini_batch_n=2, C=C)
        restored.load_state_dict(state)
        restored_pred = restored.predict({"f1": 0.42, "f2": 0.84})

        assert math.isclose(original_pred, restored_pred, rel_tol=1e-9), (
            f"C={C}: original={original_pred}, restored={restored_pred}"
        )
        assert restored.stats.samples_seen == original.stats.samples_seen
        assert restored.stats.flushes == original.stats.flushes

    def test_load_rejects_non_dict_weights(self):
        _safe_river_import_or_skip()
        learner = RiverPassiveAggressiveLearner(domain="t")
        with pytest.raises(ValueError):
            learner.load_state_dict({"weights": "not a dict"})


class TestAbstractBase:
    def test_cannot_instantiate_abstract(self):
        """StreamingResidualLearner is abstract — direct instantiation fails."""
        with pytest.raises(TypeError):
            StreamingResidualLearner(domain="t")  # type: ignore[abstract]


class TestDefaults:
    def test_default_mini_batch_n_matches_panel_choice(self):
        """Panel chose N=5 in Phase 4 design review (Gemini + OpenAI agreement)."""
        assert DEFAULT_MINI_BATCH_N == 5
