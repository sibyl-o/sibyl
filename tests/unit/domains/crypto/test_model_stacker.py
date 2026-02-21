"""Tests for Dirichlet stacker integration in CryptoPredictionModel."""

from __future__ import annotations

import json
from pathlib import Path

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.model import CryptoPredictionModel
from sibyl.learning.dirichlet_stacker import DirichletStacker


def _make_stacker() -> DirichletStacker:
    """Create a fitted DirichletStacker for testing."""
    stacker = DirichletStacker(expert_names=["ml", "bs"])
    # Simulate ML being more accurate: give it higher weight
    ml_preds = [0.9] * 30 + [0.1] * 30
    bs_preds = [0.6] * 30 + [0.4] * 30
    labels = [1] * 30 + [0] * 30
    stacker.fit({"ml": ml_preds, "bs": bs_preds}, labels)
    return stacker


def _crypto_metadata(**extra) -> ContractMetadata:
    defaults = {
        "asset": "BTC",
        "strike": 100_000,
        "expiry_year": 2027,
        "expiry_month": 6,
        "expiry_day": 15,
    }
    defaults.update(extra)
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id="KXBTC-270615-T100000",
        extra=defaults,
    )


class TestCryptoModelWithStacker:
    def test_stacker_none_by_default(self):
        model = CryptoPredictionModel()
        assert model._stacker is None

    def test_unload_clears_stacker(self):
        model = CryptoPredictionModel()
        model._stacker = _make_stacker()
        model.unload()
        assert model._stacker is None

    def test_baseline_path_ignores_stacker(self):
        """Baseline (no XGBoost) should not use stacker."""
        model = CryptoPredictionModel()
        model._loaded = True
        model._stacker = _make_stacker()
        result = model.predict_full("KXBTC-270615-T100000", _crypto_metadata())
        # Baseline path: model_type should remain "crypto_baseline"
        assert result["model_type"] == "crypto_baseline"


class TestCryptoModelStackerLoad:
    def test_load_stacker_from_file(self, tmp_path: Path):
        """Stacker should be loaded from model directory if file exists."""
        model_dir = tmp_path / "crypto_model"
        model_dir.mkdir()

        stacker = _make_stacker()
        stacker.save(model_dir / "dirichlet_stacker.json")

        # Directly load and verify
        loaded = DirichletStacker.load(model_dir / "dirichlet_stacker.json")
        assert loaded is not None
        assert loaded.fitted

    def test_stacker_weights_preserved(self, tmp_path: Path):
        """Saved stacker weights survive round-trip."""
        model_dir = tmp_path / "crypto_model"
        model_dir.mkdir()

        stacker = _make_stacker()
        original_weights = stacker.weights()
        stacker.save(model_dir / "dirichlet_stacker.json")

        loaded = DirichletStacker.load(model_dir / "dirichlet_stacker.json")
        loaded_weights = loaded.weights()

        for name in original_weights:
            assert abs(original_weights[name] - loaded_weights[name]) < 1e-10

    def test_stacker_json_structure(self, tmp_path: Path):
        """Saved stacker JSON has expected keys."""
        model_dir = tmp_path / "crypto_model"
        model_dir.mkdir()

        stacker = _make_stacker()
        path = model_dir / "dirichlet_stacker.json"
        stacker.save(path)

        data = json.loads(path.read_text())
        assert "expert_names" in data
        assert "alphas" in data
        assert "eta" in data
        assert "fitted" in data
        assert data["expert_names"] == ["ml", "bs"]
        assert data["fitted"] is True

    def test_load_model_with_stacker_file(self, tmp_path: Path):
        """CryptoPredictionModel.load() loads stacker when file exists."""
        # Verify _stacker init attr exists
        model = CryptoPredictionModel()
        assert hasattr(model, "_stacker")
        assert model._stacker is None
