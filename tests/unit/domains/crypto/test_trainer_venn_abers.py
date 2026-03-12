"""Tests for Venn-ABERS integration in CryptoModelTrainer."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from sibyl.domains.crypto.data.schema import PriceBar
from sibyl.domains.crypto.data.store import CryptoDataStore
from sibyl.domains.crypto.trainer import CryptoModelTrainer
from sibyl.learning.venn_abers import VennAbersCalibrator


def _generate_price_data(
    n: int = 500,
    start_price: float = 50000.0,
) -> list[PriceBar]:
    """Generate synthetic daily BTC price bars."""
    rng = np.random.default_rng(42)
    bars = []
    price = start_price
    for i in range(n):
        ret = rng.normal(0.001, 0.02)
        price *= 1 + ret
        bars.append(
            PriceBar(
                timestamp=datetime(2023, 1, 1, tzinfo=UTC) + timedelta(days=i),
                open=price * (1 + rng.normal(0, 0.003)),
                high=price * (1 + abs(rng.normal(0, 0.01))),
                low=price * (1 - abs(rng.normal(0, 0.01))),
                close=price,
                volume=float(rng.uniform(100, 1000)),
            )
        )
    return bars


class TestFitVennAbers:
    """Tests for _fit_venn_abers method."""

    def test_returns_calibrator(self, tmp_path):
        """_fit_venn_abers returns a VennAbersCalibrator."""
        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "model"),
        )
        rng = np.random.default_rng(42)
        proba = rng.random(100)
        labels = (proba > 0.5).astype(int)

        cal = trainer._fit_venn_abers(proba, labels)
        assert isinstance(cal, VennAbersCalibrator)

    def test_produces_valid_intervals(self, tmp_path):
        """Fitted calibrator produces p_lower <= p_upper."""
        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "model"),
        )
        rng = np.random.default_rng(42)
        proba = rng.random(200)
        labels = (proba > 0.5).astype(int)

        cal = trainer._fit_venn_abers(proba, labels)
        assert cal is not None

        for score in [0.1, 0.3, 0.5, 0.7, 0.9]:
            lo, hi = cal.predict_interval(score)
            assert lo <= hi
            assert 0.0 <= lo <= 1.0
            assert 0.0 <= hi <= 1.0

    def test_returns_none_on_failure(self, tmp_path):
        """Returns None gracefully if fitting fails."""
        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "model"),
        )
        # Empty arrays should cause VennAbersCalibrator.fit() to raise
        cal = trainer._fit_venn_abers(np.array([]), np.array([]))
        assert cal is None


class TestSaveModelVennAbers:
    """Tests for Venn-ABERS persistence in _save_model."""

    def test_writes_venn_abers_json(self, tmp_path):
        """_save_model writes venn_abers.json when calibrator provided."""
        from unittest.mock import MagicMock

        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "model"),
        )

        mock_model = MagicMock()
        mock_model.save_model = MagicMock()

        cal = VennAbersCalibrator()
        cal.fit([0.1, 0.3, 0.5, 0.7, 0.9], [0, 0, 1, 1, 1])

        trainer._save_model(
            model=mock_model,
            feature_names=["f1", "f2"],
            metrics={"accuracy": 0.8},
            venn_abers=cal,
        )

        venn_path = tmp_path / "model" / "venn_abers.json"
        assert venn_path.exists()
        data = json.loads(venn_path.read_text())
        assert "scores" in data
        assert "labels" in data

    def test_skips_when_none(self, tmp_path):
        """_save_model does NOT write venn_abers.json when calibrator is None."""
        from unittest.mock import MagicMock

        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "model"),
        )

        mock_model = MagicMock()
        mock_model.save_model = MagicMock()

        trainer._save_model(
            model=mock_model,
            feature_names=["f1", "f2"],
            metrics={"accuracy": 0.8},
            venn_abers=None,
        )

        venn_path = tmp_path / "model" / "venn_abers.json"
        assert not venn_path.exists()

    def test_round_trip_save_load(self, tmp_path):
        """Saved calibrator can be loaded and produces same intervals."""
        cal = VennAbersCalibrator()
        cal.fit([0.1, 0.2, 0.4, 0.6, 0.8, 0.9], [0, 0, 0, 1, 1, 1])

        path = tmp_path / "venn_abers.json"
        cal.save(path)

        loaded = VennAbersCalibrator.load(path)

        for score in [0.15, 0.5, 0.85]:
            orig = cal.predict_interval(score)
            reloaded = loaded.predict_interval(score)
            assert orig[0] == pytest.approx(reloaded[0])
            assert orig[1] == pytest.approx(reloaded[1])

    def test_save_model_accepts_venn_abers_param(self, tmp_path):
        """_save_model signature accepts venn_abers parameter."""
        import inspect

        sig = inspect.signature(CryptoModelTrainer._save_model)
        assert "venn_abers" in sig.parameters


@pytest.mark.slow
class TestTrainSavesVennAbers:
    """Integration: full train() saves venn_abers.json."""

    def test_full_train_saves_venn_abers(self, tmp_path):
        """Training on synthetic data produces venn_abers.json artifact."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )

        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[3, 7],
        )

        venn_path = output_dir / "venn_abers.json"
        assert venn_path.exists()

        # Verify it's loadable and produces intervals
        cal = VennAbersCalibrator.load(venn_path)
        lo, hi = cal.predict_interval(0.5)
        assert lo <= hi

        # Metrics should still be returned unchanged
        assert "accuracy" in metrics
        assert "auc" in metrics
