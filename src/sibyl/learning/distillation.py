"""Ensemble knowledge distillation to a single student model.

Compresses an N-model ensemble into a single XGBoost model by training
on interpolated soft (temperature-scaled) and hard labels.  This gives
Nx inference speedup while retaining most of the ensemble's accuracy.

    soft_labels = sigmoid(logit(p) / T) for each teacher
    loss = alpha * MSE(student, soft_mean) + (1-alpha) * MSE(student, hard_labels)

Reference:
    Hinton, G., Vinyals, O. & Dean, J. (2015). "Distilling the Knowledge
    in a Neural Network." arXiv:1503.02531.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

_EPS = 1e-7  # clamp for logit safety


@dataclass
class DistillationConfig:
    """Configuration for ensemble distillation."""

    temperature: float = 2.0  # softening temperature T
    alpha: float = 0.7  # weight on soft labels (1-alpha on hard)
    student_params: dict[str, Any] | None = None  # XGBoost params for student


@dataclass(frozen=True)
class DistillationResult:
    """Outcome of a distillation run."""

    student_accuracy: float
    teacher_accuracy: float
    agreement_rate: float  # fraction where student agrees with teacher
    compression_ratio: float  # n_teachers -> 1


def _get_teacher_proba(teacher: Any, X: np.ndarray) -> np.ndarray:
    """Extract P(class=1) from a teacher, handling 1D and 2D outputs."""
    raw = teacher.predict_proba(X)
    raw = np.asarray(raw)
    if raw.ndim == 2:
        return raw[:, 1]
    return raw


def _soften(proba: np.ndarray, temperature: float) -> np.ndarray:
    """Temperature-scale probabilities via logit space.

    logit(p) / T -> sigmoid -> softened probability.
    """
    p = np.clip(proba, _EPS, 1.0 - _EPS)
    logits = np.log(p / (1.0 - p))
    scaled = logits / temperature
    return 1.0 / (1.0 + np.exp(-scaled))  # type: ignore[no-any-return]


class EnsembleDistiller:
    """Distill an N-teacher ensemble into a single XGBoost student."""

    def __init__(self, config: DistillationConfig | None = None) -> None:
        self.config = config or DistillationConfig()
        self._student: Any | None = None
        self._fitted: bool = False

    def distill(
        self,
        teachers: list[Any],
        X_train: np.ndarray,
        y_train: np.ndarray,
        X_val: np.ndarray,
        y_val: np.ndarray,
    ) -> DistillationResult:
        """Train a student model on blended soft/hard labels.

        Args:
            teachers: Objects with ``predict_proba(X)`` returning P(class=1).
            X_train: Training features.
            y_train: Hard binary labels (0/1).
            X_val: Validation features.
            y_val: Validation hard labels.

        Returns:
            DistillationResult with accuracy and agreement metrics.
        """
        import xgboost as xgb

        if not teachers:
            raise ValueError("Must provide at least one teacher")

        n_teachers = len(teachers)

        # 1. Collect teacher soft predictions on training data
        teacher_preds = np.stack([_get_teacher_proba(t, X_train) for t in teachers], axis=0)
        soft_mean = _soften(teacher_preds, self.config.temperature).mean(axis=0)

        # 2. Blend soft and hard labels
        alpha = self.config.alpha
        blended = alpha * soft_mean + (1.0 - alpha) * y_train.astype(np.float64)

        # 3. Train XGBoost student on blended labels
        default_params: dict[str, Any] = {
            "max_depth": 6,
            "n_estimators": 200,
            "learning_rate": 0.1,
            "objective": "reg:squarederror",
        }
        if self.config.student_params:
            default_params.update(self.config.student_params)

        self._student = xgb.XGBRegressor(**default_params)
        self._student.fit(X_train, blended)
        self._fitted = True

        # 4. Evaluate on validation set
        student_proba = self.predict_proba(X_val)
        student_class = (student_proba > 0.5).astype(int)

        teacher_val_preds = np.stack([_get_teacher_proba(t, X_val) for t in teachers], axis=0)
        teacher_mean = teacher_val_preds.mean(axis=0)
        teacher_class = (teacher_mean > 0.5).astype(int)

        student_acc = float((student_class == y_val).mean())
        teacher_acc = float((teacher_class == y_val).mean())
        agreement = float((student_class == teacher_class).mean())

        result = DistillationResult(
            student_accuracy=student_acc,
            teacher_accuracy=teacher_acc,
            agreement_rate=agreement,
            compression_ratio=float(n_teachers),
        )
        logger.info(
            "Distillation complete: student_acc=%.4f teacher_acc=%.4f "
            "agreement=%.4f compression=%dx",
            result.student_accuracy,
            result.teacher_accuracy,
            result.agreement_rate,
            n_teachers,
        )
        return result

    @property
    def student(self) -> Any | None:
        """The trained XGBoost student model, or None if not yet distilled."""
        return self._student

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """Return P(class=1) predictions from the student model."""
        if not self._fitted:
            raise RuntimeError("Must call distill() before predict_proba()")
        preds = self._student.predict(X)  # type: ignore[union-attr]
        return np.clip(preds, 0.0, 1.0)  # type: ignore[no-any-return]

    def save(self, path: str | Path) -> None:
        """Save student model + config to *path*.

        Writes:
          - *path*              -- XGBoost model file
          - *path*.config.json  -- distillation config
        """
        if not self._fitted:
            raise RuntimeError("Must call distill() before save()")
        path = Path(path)
        self._student.save_model(str(path))  # type: ignore[union-attr]
        config_path = path.with_suffix(".config.json")
        config_path.write_text(json.dumps(asdict(self.config), indent=2))
        logger.info("Saved distilled student to %s", path)

    @classmethod
    def load(cls, path: str | Path) -> EnsembleDistiller:
        """Load a distilled student from *path*."""
        import xgboost as xgb

        path = Path(path)
        config_path = path.with_suffix(".config.json")
        if config_path.exists():
            raw = json.loads(config_path.read_text())
            config = DistillationConfig(
                temperature=raw.get("temperature", 2.0),
                alpha=raw.get("alpha", 0.7),
                student_params=raw.get("student_params"),
            )
        else:
            config = DistillationConfig()

        distiller = cls(config)
        distiller._student = xgb.XGBRegressor()
        distiller._student.load_model(str(path))
        distiller._fitted = True
        return distiller
