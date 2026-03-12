"""Tests for DirichletStacker retraining with DL experts (Phase 6)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.crypto.trainer import CryptoModelTrainer
from sibyl.learning.dirichlet_stacker import DirichletStacker

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def trainer(tmp_path):
    """CryptoModelTrainer with tmp output dir."""
    return CryptoModelTrainer(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "model"),
    )


@pytest.fixture
def val_df():
    """Synthetic validation DataFrame with features and labels (200 rows)."""
    rng = np.random.default_rng(42)
    n = 200
    df = pd.DataFrame(
        {
            "feat_0": rng.standard_normal(n),
            "feat_1": rng.standard_normal(n),
            "feat_2": rng.standard_normal(n),
            "feat_3": rng.standard_normal(n),
            "label": rng.integers(0, 2, size=n),
            # OHLCV for ChronosLite alignment
            "open": 50000 + rng.standard_normal(n) * 1000,
            "high": 51000 + rng.standard_normal(n) * 1000,
            "low": 49000 + rng.standard_normal(n) * 1000,
            "close": 50000 + rng.standard_normal(n) * 1000,
            "volume": rng.uniform(100, 1000, n),
        }
    )
    return df


@pytest.fixture
def pruned_features():
    return ["feat_0", "feat_1", "feat_2", "feat_3"]


@pytest.fixture
def base_probs():
    """ML and BS probabilities for 200 val samples."""
    rng = np.random.default_rng(42)
    return rng.uniform(0.2, 0.8, 200), rng.uniform(0.3, 0.7, 200)


def _make_mock_dl_model(lookback: int = 30, n_features: int = 4):
    """Create a mock DL model that returns sensible predictions."""
    model = MagicMock()
    model.is_fitted = True
    model.lookback = lookback

    def _predict_proba(X_seq):
        # Return uniform-ish probs, shape (batch,)
        rng = np.random.default_rng(99)
        if X_seq.ndim == 3:
            return rng.uniform(0.3, 0.7, X_seq.shape[0]).astype(np.float32)
        return 0.5

    model.predict_proba = MagicMock(side_effect=_predict_proba)
    return model


def _save_mock_dl_model(model_dir: Path, expert_name: str):
    """Save minimal DL model artifacts so load() can be mocked."""
    subdir = model_dir / expert_name
    subdir.mkdir(parents=True, exist_ok=True)
    (subdir / "config.json").write_text(
        json.dumps(
            {
                "input_dim": 4,
                "lookback": 30,
            }
        )
    )


# ---------------------------------------------------------------------------
# Test: Retraining produces multi-expert stacker
# ---------------------------------------------------------------------------


class TestRetrainProducesMultiExpert:
    def test_retrain_with_tft_adds_expert(self, trainer, val_df, pruned_features, base_probs):
        """After retraining with TFT, stacker has ml+bs+tft."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        mock_model = _make_mock_dl_model(lookback=30, n_features=4)
        tft_dir = Path(trainer._output_dir) / "tft"
        tft_dir.mkdir(parents=True, exist_ok=True)

        with patch(
            "sibyl.domains.crypto.tft_model.TFTCryptoModel.load",
            return_value=mock_model,
        ):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
            )

        assert result is not None
        assert isinstance(result, DirichletStacker)
        assert "tft" in result._expert_names
        assert "ml" in result._expert_names
        assert "bs" in result._expert_names

    def test_retrain_with_multiple_experts(self, trainer, val_df, pruned_features, base_probs):
        """After retraining with TFT+iTransformer+PatchTST, stacker has 5 experts."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        for subdir in ["tft", "itransformer", "patch_tst"]:
            d = Path(trainer._output_dir) / subdir
            d.mkdir(parents=True, exist_ok=True)

        mock_model_30 = _make_mock_dl_model(lookback=30)
        mock_model_24 = _make_mock_dl_model(lookback=24)

        with (
            patch(
                "sibyl.domains.crypto.tft_model.TFTCryptoModel.load",
                return_value=mock_model_30,
            ),
            patch(
                "sibyl.domains.crypto.itransformer_model.ITransformerModel.load",
                return_value=mock_model_24,
            ),
            patch(
                "sibyl.domains.crypto.patch_tst_model.PatchTSTModel.load",
                return_value=mock_model_30,
            ),
        ):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
                use_itransformer=True,
                use_patch_tst=True,
            )

        assert result is not None
        assert len(result._expert_names) == 5
        assert set(result._expert_names) == {"ml", "bs", "tft", "itransformer", "patch_tst"}


# ---------------------------------------------------------------------------
# Test: Weights are non-uniform
# ---------------------------------------------------------------------------


class TestWeightsAfterRetrain:
    def test_weights_non_uniform(self, trainer, val_df, pruned_features, base_probs):
        """After retraining, not all alphas are equal (experts differ in accuracy)."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        tft_dir = Path(trainer._output_dir) / "tft"
        tft_dir.mkdir(parents=True, exist_ok=True)

        mock_model = _make_mock_dl_model(lookback=30)

        with patch(
            "sibyl.domains.crypto.tft_model.TFTCryptoModel.load",
            return_value=mock_model,
        ):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
            )

        assert result is not None
        # With actual data, different experts get different weights
        alpha_values = list(result._alphas.values())
        assert not all(a == alpha_values[0] for a in alpha_values), (
            "All alphas should not be identical after fitting"
        )

    def test_all_experts_have_nonzero_alpha(self, trainer, val_df, pruned_features, base_probs):
        """Every expert in the retrained stacker has alpha > 0."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        for subdir in ["tft", "mamba"]:
            (Path(trainer._output_dir) / subdir).mkdir(parents=True, exist_ok=True)

        mock = _make_mock_dl_model(lookback=30)

        with (
            patch("sibyl.domains.crypto.tft_model.TFTCryptoModel.load", return_value=mock),
            patch("sibyl.domains.crypto.mamba_model.MambaCryptoModel.load", return_value=mock),
        ):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
                use_mamba=True,
            )

        assert result is not None
        for name, alpha in result._alphas.items():
            assert alpha > 0, f"Expert {name} has alpha=0"


# ---------------------------------------------------------------------------
# Test: Sequence alignment
# ---------------------------------------------------------------------------


class TestSequenceAlignment:
    def test_different_lookbacks_aligned(self, trainer, val_df, pruned_features, base_probs):
        """Experts with different lookbacks (24 vs 30) produce same-length output."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        for subdir in ["tft", "itransformer"]:
            (Path(trainer._output_dir) / subdir).mkdir(parents=True, exist_ok=True)

        mock_30 = _make_mock_dl_model(lookback=30)
        mock_24 = _make_mock_dl_model(lookback=24)

        with (
            patch("sibyl.domains.crypto.tft_model.TFTCryptoModel.load", return_value=mock_30),
            patch(
                "sibyl.domains.crypto.itransformer_model.ITransformerModel.load",
                return_value=mock_24,
            ),
        ):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
                use_itransformer=True,
            )

        assert result is not None
        # effective_len should be 200 - 30 = 170 (max lookback = 30)
        assert result.n_updates == 170

    def test_max_lookback_determines_truncation(self, trainer, pruned_features):
        """With lookback=30 and n=50, effective_len = 50 - 30 = 20."""
        rng = np.random.default_rng(42)
        n = 50
        df = pd.DataFrame(
            {
                "feat_0": rng.standard_normal(n),
                "feat_1": rng.standard_normal(n),
                "feat_2": rng.standard_normal(n),
                "feat_3": rng.standard_normal(n),
                "label": rng.integers(0, 2, size=n),
            }
        )

        (Path(trainer._output_dir) / "tft").mkdir(parents=True, exist_ok=True)
        mock = _make_mock_dl_model(lookback=30)

        with patch("sibyl.domains.crypto.tft_model.TFTCryptoModel.load", return_value=mock):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=df,
                y_val_cal=df["label"].values,
                ml_probs=rng.uniform(0.2, 0.8, n),
                bs_probs=rng.uniform(0.3, 0.7, n),
                pruned_features=pruned_features,
                use_tft=True,
            )

        assert result is not None
        assert result.n_updates == 20  # 50 - 30

    def test_val_too_short_returns_none(self, trainer, pruned_features):
        """If val set <= max lookback, returns None."""
        rng = np.random.default_rng(42)
        n = 30  # exactly = lookback, so effective_len = 0
        df = pd.DataFrame(
            {
                "feat_0": rng.standard_normal(n),
                "feat_1": rng.standard_normal(n),
                "feat_2": rng.standard_normal(n),
                "feat_3": rng.standard_normal(n),
                "label": rng.integers(0, 2, size=n),
            }
        )

        (Path(trainer._output_dir) / "tft").mkdir(parents=True, exist_ok=True)
        mock = _make_mock_dl_model(lookback=30)

        with patch("sibyl.domains.crypto.tft_model.TFTCryptoModel.load", return_value=mock):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=df,
                y_val_cal=df["label"].values,
                ml_probs=rng.uniform(0.2, 0.8, n),
                bs_probs=rng.uniform(0.3, 0.7, n),
                pruned_features=pruned_features,
                use_tft=True,
            )

        assert result is None


# ---------------------------------------------------------------------------
# Test: Graceful degradation
# ---------------------------------------------------------------------------


class TestGracefulDegradation:
    def test_dl_load_failure_returns_none(self, trainer, val_df, pruned_features, base_probs):
        """If DL model fails to load, returns None (keeps 2-expert stacker)."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        (Path(trainer._output_dir) / "tft").mkdir(parents=True, exist_ok=True)

        with patch(
            "sibyl.domains.crypto.tft_model.TFTCryptoModel.load",
            side_effect=RuntimeError("model corrupt"),
        ):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
            )

        assert result is None

    def test_dl_predict_failure_skips_expert(self, trainer, val_df, pruned_features, base_probs):
        """If DL model prediction fails, that expert is skipped."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        for subdir in ["tft", "mamba"]:
            (Path(trainer._output_dir) / subdir).mkdir(parents=True, exist_ok=True)

        # TFT fails, Mamba succeeds
        bad_model = MagicMock()
        bad_model.predict_proba = MagicMock(side_effect=RuntimeError("inference error"))

        good_model = _make_mock_dl_model(lookback=30)

        with (
            patch(
                "sibyl.domains.crypto.tft_model.TFTCryptoModel.load",
                return_value=bad_model,
            ),
            patch(
                "sibyl.domains.crypto.mamba_model.MambaCryptoModel.load",
                return_value=good_model,
            ),
        ):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
                use_mamba=True,
            )

        assert result is not None
        assert "mamba" in result._expert_names
        assert "tft" not in result._expert_names

    def test_missing_model_dir_skips_expert(self, trainer, val_df, pruned_features, base_probs):
        """If DL model dir doesn't exist, that expert is skipped."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        # Only create mamba dir, not tft
        (Path(trainer._output_dir) / "mamba").mkdir(parents=True, exist_ok=True)

        mock = _make_mock_dl_model(lookback=30)

        with patch("sibyl.domains.crypto.mamba_model.MambaCryptoModel.load", return_value=mock):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
                use_mamba=True,
            )

        assert result is not None
        assert "mamba" in result._expert_names
        assert "tft" not in result._expert_names


# ---------------------------------------------------------------------------
# Test: No DL experts
# ---------------------------------------------------------------------------


class TestNoDLExperts:
    def test_no_flags_returns_none(self, trainer, val_df, pruned_features, base_probs):
        """When no DL flags enabled, returns None."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        result = trainer._retrain_stacker_with_dl_experts(
            val_cal_calibrate_df=val_df,
            y_val_cal=y_val,
            ml_probs=ml_probs,
            bs_probs=bs_probs,
            pruned_features=pruned_features,
        )

        assert result is None

    def test_flags_but_no_dirs_returns_none(self, trainer, val_df, pruned_features, base_probs):
        """Flags enabled but model dirs don't exist → returns None."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        result = trainer._retrain_stacker_with_dl_experts(
            val_cal_calibrate_df=val_df,
            y_val_cal=y_val,
            ml_probs=ml_probs,
            bs_probs=bs_probs,
            pruned_features=pruned_features,
            use_tft=True,
            use_mamba=True,
        )

        assert result is None


# ---------------------------------------------------------------------------
# Test: Save/load roundtrip
# ---------------------------------------------------------------------------


class TestSaveLoadRoundtrip:
    def test_retrained_saves_all_experts(self, trainer, val_df, pruned_features, base_probs):
        """Retrained stacker JSON has full expert list."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        (Path(trainer._output_dir) / "tft").mkdir(parents=True, exist_ok=True)
        mock = _make_mock_dl_model(lookback=30)

        with patch("sibyl.domains.crypto.tft_model.TFTCryptoModel.load", return_value=mock):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
            )

        assert result is not None

        # Verify JSON on disk
        stacker_path = Path(trainer._output_dir) / "dirichlet_stacker.json"
        assert stacker_path.exists()
        data = json.loads(stacker_path.read_text())
        assert "tft" in data["expert_names"]
        assert "ml" in data["expert_names"]
        assert "bs" in data["expert_names"]
        assert data["n_updates"] > 0

    def test_loaded_stacker_matches_saved(self, trainer, val_df, pruned_features, base_probs):
        """Load the saved stacker and verify it matches."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        (Path(trainer._output_dir) / "tft").mkdir(parents=True, exist_ok=True)
        mock = _make_mock_dl_model(lookback=30)

        with patch("sibyl.domains.crypto.tft_model.TFTCryptoModel.load", return_value=mock):
            original = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
            )

        stacker_path = Path(trainer._output_dir) / "dirichlet_stacker.json"
        loaded = DirichletStacker.load(stacker_path)

        assert loaded._expert_names == original._expert_names
        assert loaded._alphas == original._alphas
        assert loaded.n_updates == original.n_updates


# ---------------------------------------------------------------------------
# Test: combine() uses all experts after retraining
# ---------------------------------------------------------------------------


class TestCombineUsesAllExperts:
    def test_combine_includes_dl_expert(self, trainer, val_df, pruned_features, base_probs):
        """After retrain, combine() uses TFT predictions when provided."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        (Path(trainer._output_dir) / "tft").mkdir(parents=True, exist_ok=True)
        mock = _make_mock_dl_model(lookback=30)

        with patch("sibyl.domains.crypto.tft_model.TFTCryptoModel.load", return_value=mock):
            stacker = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
            )

        assert stacker is not None

        # combine with all 3 experts
        prob_all = stacker.combine(
            {"ml": 0.6, "bs": 0.4, "tft": 0.8},
            "test-contract",
        )
        # combine with only ml+bs
        prob_2 = stacker.combine(
            {"ml": 0.6, "bs": 0.4},
            "test-contract-2",
        )
        # If TFT has any weight, including it with a high prob should shift result up
        # (TFT=0.8 pulls the average higher than just ml=0.6 + bs=0.4)
        assert prob_all > prob_2

    def test_combine_graceful_missing_expert(self, trainer, val_df, pruned_features, base_probs):
        """combine() works even if some experts are missing from expert_probs."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        for subdir in ["tft", "mamba"]:
            (Path(trainer._output_dir) / subdir).mkdir(parents=True, exist_ok=True)

        mock = _make_mock_dl_model(lookback=30)

        with (
            patch("sibyl.domains.crypto.tft_model.TFTCryptoModel.load", return_value=mock),
            patch("sibyl.domains.crypto.mamba_model.MambaCryptoModel.load", return_value=mock),
        ):
            stacker = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
                use_mamba=True,
            )

        assert stacker is not None
        # Provide only ml+bs (no DL experts) — should still work
        prob = stacker.combine({"ml": 0.6, "bs": 0.4}, "contract-3")
        assert 0.01 <= prob <= 0.99


# ---------------------------------------------------------------------------
# Test: n_updates reflects correct count
# ---------------------------------------------------------------------------


class TestNUpdates:
    def test_n_updates_equals_effective_len(self, trainer, val_df, pruned_features, base_probs):
        """n_updates == len(val) - max_lookback."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        (Path(trainer._output_dir) / "tft").mkdir(parents=True, exist_ok=True)
        mock = _make_mock_dl_model(lookback=30)

        with patch("sibyl.domains.crypto.tft_model.TFTCryptoModel.load", return_value=mock):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
            )

        assert result is not None
        expected = len(val_df) - 30  # 200 - 30 = 170
        assert result.n_updates == expected


# ---------------------------------------------------------------------------
# Test: ChronosLite handling
# ---------------------------------------------------------------------------


class TestChronosLiteRetrain:
    def test_chronos_skipped_when_no_ohlcv_data(self, trainer, val_df, pruned_features, base_probs):
        """ChronosLite skipped when store has no OHLCV data."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        (Path(trainer._output_dir) / "chronos_lite").mkdir(parents=True, exist_ok=True)

        # Mock the store to return empty data
        trainer._store = MagicMock()
        trainer._store.load.return_value = pd.DataFrame()

        result = trainer._retrain_stacker_with_dl_experts(
            val_cal_calibrate_df=val_df,
            y_val_cal=y_val,
            ml_probs=ml_probs,
            bs_probs=bs_probs,
            pruned_features=pruned_features,
            use_chronos=True,
        )

        # No DL experts succeeded → None
        assert result is None

    def test_chronos_with_feature_experts(self, trainer, val_df, pruned_features, base_probs):
        """ChronosLite failure doesn't block other feature-based experts."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        for subdir in ["tft", "chronos_lite"]:
            (Path(trainer._output_dir) / subdir).mkdir(parents=True, exist_ok=True)

        mock_tft = _make_mock_dl_model(lookback=30)
        trainer._store = MagicMock()
        trainer._store.load.return_value = pd.DataFrame()  # ChronosLite will fail

        with patch("sibyl.domains.crypto.tft_model.TFTCryptoModel.load", return_value=mock_tft):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
                use_chronos=True,
            )

        assert result is not None
        assert "tft" in result._expert_names
        assert "chronos_lite" not in result._expert_names


# ---------------------------------------------------------------------------
# Test: Partial DL experts
# ---------------------------------------------------------------------------


class TestPartialDLExperts:
    def test_some_succeed_some_fail(self, trainer, val_df, pruned_features, base_probs):
        """If 2/4 DL experts fail, stacker uses the 2 that succeeded."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        for subdir in ["tft", "itransformer", "patch_tst", "mamba"]:
            (Path(trainer._output_dir) / subdir).mkdir(parents=True, exist_ok=True)

        good_model = _make_mock_dl_model(lookback=30)
        bad_model = MagicMock()
        bad_model.predict_proba = MagicMock(side_effect=RuntimeError("fail"))

        with (
            patch(
                "sibyl.domains.crypto.tft_model.TFTCryptoModel.load",
                return_value=good_model,
            ),
            patch(
                "sibyl.domains.crypto.itransformer_model.ITransformerModel.load",
                side_effect=RuntimeError("corrupt"),
            ),
            patch(
                "sibyl.domains.crypto.patch_tst_model.PatchTSTModel.load",
                return_value=bad_model,
            ),
            patch(
                "sibyl.domains.crypto.mamba_model.MambaCryptoModel.load",
                return_value=good_model,
            ),
        ):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
                use_itransformer=True,
                use_patch_tst=True,
                use_mamba=True,
            )

        assert result is not None
        assert set(result._expert_names) == {"ml", "bs", "tft", "mamba"}
        assert "itransformer" not in result._expert_names
        assert "patch_tst" not in result._expert_names


# ---------------------------------------------------------------------------
# Test: Stacker is fitted
# ---------------------------------------------------------------------------


class TestStackerFitted:
    def test_retrained_stacker_is_fitted(self, trainer, val_df, pruned_features, base_probs):
        """Retrained stacker has fitted=True."""
        ml_probs, bs_probs = base_probs
        y_val = val_df["label"].values

        (Path(trainer._output_dir) / "tft").mkdir(parents=True, exist_ok=True)
        mock = _make_mock_dl_model(lookback=30)

        with patch("sibyl.domains.crypto.tft_model.TFTCryptoModel.load", return_value=mock):
            result = trainer._retrain_stacker_with_dl_experts(
                val_cal_calibrate_df=val_df,
                y_val_cal=y_val,
                ml_probs=ml_probs,
                bs_probs=bs_probs,
                pruned_features=pruned_features,
                use_tft=True,
            )

        assert result is not None
        assert result.fitted is True
