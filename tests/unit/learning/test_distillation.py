"""Tests for ensemble knowledge distillation (Hinton et al. 2015)."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.learning.distillation import (
    DistillationConfig,
    DistillationResult,
    EnsembleDistiller,
    _soften,
)


class DummyTeacher:
    """Minimal teacher with a seeded random predict_proba."""

    def __init__(self, seed: int = 42) -> None:
        self._rng = np.random.default_rng(seed)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        return self._rng.random(len(X))


class DummyTeacher2D:
    """Teacher returning sklearn-style (n, 2) array."""

    def __init__(self, seed: int = 7) -> None:
        self._rng = np.random.default_rng(seed)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        p1 = self._rng.random(len(X))
        return np.column_stack([1 - p1, p1])


def _make_data(
    n_train: int = 200, n_val: int = 80, n_features: int = 5, seed: int = 0
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    X_train = rng.standard_normal((n_train, n_features))
    y_train = rng.integers(0, 2, size=n_train)
    X_val = rng.standard_normal((n_val, n_features))
    y_val = rng.integers(0, 2, size=n_val)
    return X_train, y_train, X_val, y_val


class TestDistillationConfig:
    def test_config_defaults(self) -> None:
        cfg = DistillationConfig()
        assert cfg.temperature == 2.0
        assert cfg.alpha == 0.7
        assert cfg.student_params is None

    def test_config_custom(self) -> None:
        cfg = DistillationConfig(temperature=5.0, alpha=0.5, student_params={"max_depth": 3})
        assert cfg.temperature == 5.0
        assert cfg.alpha == 0.5
        assert cfg.student_params == {"max_depth": 3}


class TestEnsembleDistiller:
    def test_distill_basic(self) -> None:
        """Distill 3 dummy teachers; result fields are sensible."""
        teachers = [DummyTeacher(seed=i) for i in range(3)]
        X_train, y_train, X_val, y_val = _make_data()

        distiller = EnsembleDistiller()
        result = distiller.distill(teachers, X_train, y_train, X_val, y_val)

        assert isinstance(result, DistillationResult)
        assert 0.0 <= result.student_accuracy <= 1.0
        assert 0.0 <= result.teacher_accuracy <= 1.0
        assert 0.0 <= result.agreement_rate <= 1.0
        assert result.compression_ratio == 3.0
        assert distiller.student is not None

    def test_distill_handles_2d_teacher(self) -> None:
        """Teachers returning (n, 2) arrays are handled correctly."""
        teachers = [DummyTeacher(seed=0), DummyTeacher2D(seed=1)]
        X_train, y_train, X_val, y_val = _make_data()

        distiller = EnsembleDistiller()
        result = distiller.distill(teachers, X_train, y_train, X_val, y_val)

        assert 0.0 <= result.student_accuracy <= 1.0
        assert result.compression_ratio == 2.0

    def test_predict_before_distill_raises(self) -> None:
        distiller = EnsembleDistiller()
        with pytest.raises(RuntimeError, match="Must call distill"):
            distiller.predict_proba(np.zeros((5, 3)))

    def test_temperature_effect(self) -> None:
        """Higher temperature produces softer (more uniform) labels."""
        proba = np.array([0.1, 0.9, 0.3, 0.7, 0.95])

        soft_t1 = _soften(proba, temperature=1.0)
        soft_t5 = _soften(proba, temperature=5.0)

        # At T=1 the distribution should be more spread than at T=5
        # Variance from 0.5 should be smaller at higher T
        var_t1 = np.var(soft_t1 - 0.5)
        var_t5 = np.var(soft_t5 - 0.5)
        assert var_t5 < var_t1, (
            f"Higher T should produce softer labels: var(T=5)={var_t5:.4f} >= var(T=1)={var_t1:.4f}"
        )

    def test_save_load_roundtrip(self, tmp_path: object) -> None:
        """Distill, save, load, predict: predictions match."""
        from pathlib import Path

        teachers = [DummyTeacher(seed=i) for i in range(3)]
        X_train, y_train, X_val, y_val = _make_data()

        distiller = EnsembleDistiller(DistillationConfig(temperature=3.0, alpha=0.6))
        distiller.distill(teachers, X_train, y_train, X_val, y_val)
        preds_before = distiller.predict_proba(X_val)

        model_path = Path(str(tmp_path)) / "student.json"
        distiller.save(model_path)

        loaded = EnsembleDistiller.load(model_path)
        preds_after = loaded.predict_proba(X_val)

        np.testing.assert_allclose(preds_before, preds_after, atol=1e-6)
        assert loaded.config.temperature == 3.0
        assert loaded.config.alpha == 0.6

    def test_compression_ratio(self) -> None:
        """N teachers yields compression_ratio == N."""
        n_teachers = 5
        teachers = [DummyTeacher(seed=i) for i in range(n_teachers)]
        X_train, y_train, X_val, y_val = _make_data()

        distiller = EnsembleDistiller()
        result = distiller.distill(teachers, X_train, y_train, X_val, y_val)

        assert result.compression_ratio == float(n_teachers)
