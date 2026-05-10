"""Tests for the EquitiesDLStacker rank-IC-weighted convex combiner."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from sibyl.domains.equities.dl_stacker import EquitiesDLStacker


def _generate_predictions(
    *,
    expert_correlation: dict[str, float],
    n_samples: int = 200,
    rng_seed: int = 0,
) -> tuple[dict[str, list[float]], list[float]]:
    """Build synthetic (predictions, realized) where each expert has a known correlation.

    Args:
        expert_correlation: ``{expert_name: target_corr}`` — desired correlation
            between that expert's predictions and realized returns.
        n_samples: Number of (prediction, realized) pairs.
        rng_seed: Reproducibility seed.

    Returns:
        ``(expert_predictions, realized_returns)`` where realized is a fixed
        random series and each expert's predictions are constructed as
        ``corr * realized + sqrt(1 - corr^2) * noise`` so the linear (and
        rank) correlation matches the target.
    """
    rng = np.random.default_rng(rng_seed)
    realized = rng.standard_normal(n_samples)
    preds: dict[str, list[float]] = {}
    for name, target_corr in expert_correlation.items():
        target_corr = float(np.clip(target_corr, -1.0, 1.0))
        noise = rng.standard_normal(n_samples)
        signal = target_corr * realized + np.sqrt(max(0.0, 1.0 - target_corr**2)) * noise
        preds[name] = signal.tolist()
    return preds, realized.tolist()


# -- Construction & validation ----------------------------------------------


class TestConstruction:
    def test_empty_names_raises(self) -> None:
        with pytest.raises(ValueError, match="non-empty"):
            EquitiesDLStacker([])

    def test_decay_out_of_range_raises(self) -> None:
        with pytest.raises(ValueError, match="decay"):
            EquitiesDLStacker(["a", "b"], decay=1.5)
        with pytest.raises(ValueError, match="decay"):
            EquitiesDLStacker(["a", "b"], decay=0.0)

    def test_min_weight_too_high_raises(self) -> None:
        # 3 experts × min_weight=0.5 sums to 1.5 → impossible.
        with pytest.raises(ValueError, match="min_weight"):
            EquitiesDLStacker(["a", "b", "c"], min_weight=0.5)

    def test_initial_state(self) -> None:
        s = EquitiesDLStacker(["a", "b", "c"])
        assert s.fitted is False
        assert s.n_updates == 0
        assert s.rank_ics() == {"a": 0.0, "b": 0.0, "c": 0.0}

    def test_pre_fit_weights_are_uniform(self) -> None:
        s = EquitiesDLStacker(["a", "b", "c"])
        weights = s.weights()
        for w in weights.values():
            assert w == pytest.approx(1.0 / 3.0)


# -- fit / weights ----------------------------------------------------------


class TestFitAndWeights:
    def test_perfect_expert_dominates_weight(self) -> None:
        preds, realized = _generate_predictions(
            expert_correlation={"good": 0.99, "bad": 0.0},
            n_samples=300,
        )
        s = EquitiesDLStacker(["good", "bad"], min_weight=0.01)
        s.fit(preds, realized)
        weights = s.weights()
        assert s.fitted
        assert s.n_updates == 1
        # Even with the floor, the high-correlation expert should dominate.
        assert weights["good"] > 0.85
        assert weights["bad"] < 0.15
        # Weights must sum to 1.
        assert sum(weights.values()) == pytest.approx(1.0)

    def test_uncorrelated_expert_floored(self) -> None:
        preds, realized = _generate_predictions(
            expert_correlation={"useful": 0.30, "useless": -0.50},
            n_samples=300,
        )
        s = EquitiesDLStacker(["useful", "useless"], min_weight=0.05)
        s.fit(preds, realized)
        weights = s.weights()
        # The negatively-correlated expert should be at or near the floor.
        assert weights["useless"] >= 0.05 - 1e-9
        # Weights still normalized.
        assert sum(weights.values()) == pytest.approx(1.0)

    def test_fit_records_rank_ics(self) -> None:
        preds, realized = _generate_predictions(
            expert_correlation={"a": 0.5, "b": -0.2, "c": 0.0},
            n_samples=400,
            rng_seed=7,
        )
        s = EquitiesDLStacker(["a", "b", "c"])
        s.fit(preds, realized)
        ics = s.rank_ics()
        # Sanity: rank IC sign matches the correlation we engineered.
        assert ics["a"] > 0.3
        assert ics["b"] < -0.1
        assert abs(ics["c"]) < 0.15

    def test_fit_with_missing_expert_zeroes_it(self) -> None:
        preds, realized = _generate_predictions(
            expert_correlation={"a": 0.5},
            n_samples=200,
        )
        # Stacker has 'a' and 'b', but we only feed 'a'.
        s = EquitiesDLStacker(["a", "b"])
        s.fit(preds, realized)
        ics = s.rank_ics()
        assert ics["a"] != 0.0
        assert ics["b"] == 0.0


# -- combine ----------------------------------------------------------------


class TestCombine:
    def test_combine_continuous_output(self) -> None:
        preds, realized = _generate_predictions(
            expert_correlation={"a": 0.6, "b": 0.4, "c": 0.2},
            n_samples=200,
        )
        s = EquitiesDLStacker(["a", "b", "c"])
        s.fit(preds, realized)
        out = s.combine({"a": 0.05, "b": -0.02, "c": 0.10})
        assert isinstance(out, float)
        assert np.isfinite(out)
        # Output must lie within the convex hull of inputs.
        assert -0.02 <= out <= 0.10

    def test_combine_with_nan_score_treated_as_zero(self) -> None:
        s = EquitiesDLStacker(["a", "b"])
        # Pre-fit (uniform weights = 0.5 each), output should be 0.5*0 + 0.5*0.1 = 0.05.
        out = s.combine({"a": float("nan"), "b": 0.10})
        assert out == pytest.approx(0.05)

    def test_combine_with_missing_expert_treated_as_zero(self) -> None:
        s = EquitiesDLStacker(["a", "b"])
        # Pre-fit uniform weights, only 'b' present → 0.5 * 0.20.
        out = s.combine({"b": 0.20})
        assert out == pytest.approx(0.10)


# -- update -----------------------------------------------------------------


class TestUpdate:
    def test_update_pre_fit_calls_fit(self) -> None:
        preds, realized = _generate_predictions(
            expert_correlation={"a": 0.5, "b": 0.0},
            n_samples=200,
        )
        s = EquitiesDLStacker(["a", "b"])
        s.update(preds, realized)
        assert s.fitted
        assert s.n_updates == 1

    def test_update_blends_with_decay(self) -> None:
        # Round 1: 'a' is uncorrelated.
        preds_1, realized_1 = _generate_predictions(
            expert_correlation={"a": 0.0, "b": 0.0},
            n_samples=200,
            rng_seed=1,
        )
        # Round 2: 'a' is suddenly highly correlated.
        preds_2, realized_2 = _generate_predictions(
            expert_correlation={"a": 0.95, "b": 0.0},
            n_samples=200,
            rng_seed=2,
        )
        s = EquitiesDLStacker(["a", "b"], decay=0.5)  # 50/50 blend per update.
        s.fit(preds_1, realized_1)
        ic_after_fit = s.rank_ics()["a"]
        s.update(preds_2, realized_2)
        ic_after_update = s.rank_ics()["a"]
        # The new high-IC batch should pull the running estimate sharply up.
        assert ic_after_update > ic_after_fit
        # But it shouldn't fully replace it (decay blends in old).
        assert ic_after_update < 0.95
        assert s.n_updates == 2


# -- save / load ------------------------------------------------------------


class TestSaveLoad:
    def test_save_load_roundtrip(self, tmp_path: Path) -> None:
        preds, realized = _generate_predictions(
            expert_correlation={"a": 0.4, "b": 0.1, "c": -0.2},
            n_samples=300,
            rng_seed=42,
        )
        s = EquitiesDLStacker(
            ["a", "b", "c"],
            decay=0.9,
            min_weight=0.02,
            window_days=42,
        )
        s.fit(preds, realized)
        s.update(preds, realized)
        save_path = tmp_path / "dl_stacker.json"
        s.save(save_path)

        loaded = EquitiesDLStacker.load(save_path)
        assert loaded.expert_names == ["a", "b", "c"]
        assert loaded.decay == pytest.approx(0.9)
        assert loaded.min_weight == pytest.approx(0.02)
        assert loaded.window_days == 42
        assert loaded.fitted is True
        assert loaded.n_updates == 2
        for name in s.expert_names:
            assert loaded.rank_ics()[name] == pytest.approx(s.rank_ics()[name])
        # Weights should match exactly across the round-trip.
        for name, w in s.weights().items():
            assert loaded.weights()[name] == pytest.approx(w)

    def test_load_handles_missing_expert_in_file(self, tmp_path: Path) -> None:
        # File written when only ['a', 'b'] existed.
        s_old = EquitiesDLStacker(["a", "b"])
        s_old.fit(
            {"a": [1.0, 2.0, 3.0], "b": [3.0, 1.0, 2.0]},
            [1.0, 2.0, 3.0],
        )
        save_path = tmp_path / "dl_stacker.json"
        s_old.save(save_path)

        # New construction expects ['a', 'b', 'c'] — 'c' wasn't in the file.
        # The loaded stacker should still be usable; 'c' rank-IC defaults to 0.
        import json

        payload = json.loads(save_path.read_text())
        payload["expert_names"] = ["a", "b", "c"]
        save_path.write_text(json.dumps(payload))

        loaded = EquitiesDLStacker.load(save_path)
        assert loaded.rank_ics()["c"] == 0.0
        assert loaded.fitted is True
