"""Tests for Venn-ABERS integration in MLBModelTrainer."""

from __future__ import annotations

from unittest.mock import MagicMock

import numpy as np
import pytest

from sibyl.domains.mlb.trainer import MLBModelTrainer
from sibyl.learning.venn_abers import VennAbersCalibrator


@pytest.fixture
def mock_db():
    """Mock MLBDatabase."""
    return MagicMock()


@pytest.fixture
def trainer(mock_db, tmp_path):
    """Create trainer with mock DB and temp output dir."""
    return MLBModelTrainer(db=mock_db, output_dir=tmp_path)


class TestFitVennAbers:
    """Tests for _fit_venn_abers method."""

    def test_returns_calibrator(self, trainer):
        """_fit_venn_abers returns a VennAbersCalibrator."""
        rng = np.random.default_rng(42)
        proba = rng.random(100)
        labels = (proba > 0.5).astype(int)

        cal = trainer._fit_venn_abers(proba, labels)
        assert isinstance(cal, VennAbersCalibrator)

    def test_interval_ordering(self, trainer):
        """All intervals satisfy p_lower <= p_upper."""
        rng = np.random.default_rng(123)
        proba = rng.random(200)
        labels = (proba > 0.5).astype(int)

        cal = trainer._fit_venn_abers(proba, labels)
        assert cal is not None

        for score in np.linspace(0.05, 0.95, 20):
            lo, hi = cal.predict_interval(score)
            assert lo <= hi

    def test_returns_none_on_failure(self, trainer):
        """Returns None gracefully if fitting fails."""
        cal = trainer._fit_venn_abers(np.array([]), np.array([]))
        assert cal is None

    def test_with_numpy_arrays(self, trainer):
        """Works with raw numpy arrays."""
        proba = np.array([0.2, 0.4, 0.6, 0.8])
        labels = np.array([0, 0, 1, 1])

        cal = trainer._fit_venn_abers(proba, labels)
        assert isinstance(cal, VennAbersCalibrator)
