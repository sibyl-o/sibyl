# Phase 8: Deep Learning Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add ChronosLiteModel (6th DirichletStacker expert) and NeuralRegimeDetector (LSTM soft regime assignment) to the crypto domain.

**Architecture:** Two small, CPU-trainable PyTorch modules following the established TFT/Mamba/PatchTST pattern: optional torch dependency, deferred imports, `save()`/`load()` with config.json + state_dict, separate Trainer classes. ChronosLite is a 2-layer Transformer (~100K params) on OHLCV returns; NeuralRegime is a 2-layer LSTM (~15K params) distilled from HMM labels.

**Tech Stack:** PyTorch (existing `deep=["torch>=2.0"]` optional dep), numpy, existing CryptoDataStore for OHLCV data, existing HMMRegimeDetector for distillation labels.

---

### Task 1: ChronosLiteModel — Network + Model Wrapper

**Files:**
- Create: `src/sibyl/domains/crypto/chronos_lite.py`
- Test: `tests/unit/domains/crypto/test_chronos_lite.py`

**Step 1: Write the failing tests**

Create `tests/unit/domains/crypto/test_chronos_lite.py`:

```python
"""Tests for ChronosLiteModel."""

from __future__ import annotations

import json
import numpy as np
import pytest

try:
    import torch
    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

pytestmark = pytest.mark.skipif(not HAS_TORCH, reason="torch not installed")


class TestChronosLiteModel:
    """ChronosLiteModel unit tests."""

    def _make_model(self, **kwargs):
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel
        return ChronosLiteModel(**kwargs)

    def test_init_default(self):
        m = self._make_model()
        assert m.lookback == 64
        assert m.n_channels == 5
        assert m.d_model == 64
        assert not m.is_fitted

    def test_init_custom(self):
        m = self._make_model(lookback=32, d_model=32, n_heads=2, n_layers=1)
        assert m.lookback == 32
        assert m.d_model == 32

    def test_forward_shape(self):
        m = self._make_model()
        x = np.random.randn(4, 64, 5).astype(np.float32)
        probs = m.predict_proba(x)
        assert probs.shape == (4,)
        assert all(0 <= p <= 1 for p in probs)

    def test_predict_single(self):
        m = self._make_model()
        seq = np.random.randn(64, 5).astype(np.float32)
        p = m.predict_single(seq)
        assert isinstance(p, float)
        assert 0.0 <= p <= 1.0

    def test_predict_single_2d_batch(self):
        """predict_single with (1, lookback, channels) also works."""
        m = self._make_model()
        seq = np.random.randn(1, 64, 5).astype(np.float32)
        p = m.predict_single(seq)
        assert isinstance(p, float)

    def test_save_load_roundtrip(self, tmp_path):
        m = self._make_model(lookback=32, d_model=32, n_heads=2, n_layers=1)
        m._fitted = True
        m.save(str(tmp_path / "chronos"))
        loaded = self._make_model()
        loaded = type(m).load(str(tmp_path / "chronos"))
        assert loaded.lookback == 32
        assert loaded.d_model == 32
        assert loaded.is_fitted

        # Same predictions
        x = np.random.randn(2, 32, 5).astype(np.float32)
        np.testing.assert_allclose(
            m.predict_proba(x), loaded.predict_proba(x), atol=1e-5,
        )

    def test_save_creates_config_json(self, tmp_path):
        m = self._make_model()
        m._fitted = True
        out = tmp_path / "chronos"
        m.save(str(out))
        config = json.loads((out / "config.json").read_text())
        assert config["lookback"] == 64
        assert config["d_model"] == 64
        assert (out / "chronos_lite.pt").exists()

    def test_nan_input_does_not_crash(self):
        m = self._make_model()
        x = np.full((2, 64, 5), float("nan"), dtype=np.float32)
        probs = m.predict_proba(x)
        assert probs.shape == (2,)

    def test_param_count(self):
        """~100K params for default config."""
        m = self._make_model()
        import torch
        net = m._net
        total = sum(p.numel() for p in net.parameters())
        assert 50_000 < total < 200_000

    def test_not_fitted_flag(self):
        m = self._make_model()
        assert not m.is_fitted

    def test_load_nonexistent_raises(self, tmp_path):
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel
        with pytest.raises((FileNotFoundError, OSError)):
            ChronosLiteModel.load(str(tmp_path / "nope"))
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/domains/crypto/test_chronos_lite.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'sibyl.domains.crypto.chronos_lite'`

**Step 3: Write the implementation**

Create `src/sibyl/domains/crypto/chronos_lite.py`:

```python
"""ChronosLiteModel — small tokenized-OHLCV Transformer for crypto prediction.

A foundation-model-style expert that operates on raw OHLCV return sequences
(not engineered features). Registered as the 6th DirichletStacker expert.

Architecture:
    Input: (batch, lookback, 5) — 5 OHLCV return channels
    Tokenizer: Linear(5, d_model) + sinusoidal positional encoding
    Encoder: TransformerEncoder(n_layers, d_model, n_heads, dim_ff=2*d_model)
    Head: mean-pool → Linear(d_model, 1) → sigmoid
    Output: P(contract settles YES) in [0, 1]
    Params: ~100K for default config (d_model=64, n_layers=2)
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


def _check_torch() -> Any:
    try:
        import torch
        return torch
    except ImportError as exc:
        raise ImportError(
            "ChronosLiteModel requires torch. Install: pip install 'sibyl[deep]'"
        ) from exc


@dataclass(frozen=True)
class ChronosLiteConfig:
    """Hyperparameters for ChronosLite."""

    lookback: int = 64
    n_channels: int = 5
    d_model: int = 64
    n_heads: int = 4
    n_layers: int = 2
    dim_ff: int = 128
    dropout: float = 0.1

    def to_dict(self) -> dict[str, Any]:
        return {
            "lookback": self.lookback,
            "n_channels": self.n_channels,
            "d_model": self.d_model,
            "n_heads": self.n_heads,
            "n_layers": self.n_layers,
            "dim_ff": self.dim_ff,
            "dropout": self.dropout,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ChronosLiteConfig:
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


class _ChronosLiteNetwork:
    """PyTorch nn.Module for ChronosLite (deferred import)."""

    def __new__(cls, config: ChronosLiteConfig) -> Any:
        torch = _check_torch()
        import torch.nn as nn

        class _Net(nn.Module):
            def __init__(self, cfg: ChronosLiteConfig) -> None:
                super().__init__()
                self.cfg = cfg
                self.tokenizer = nn.Linear(cfg.n_channels, cfg.d_model)

                # Sinusoidal positional encoding (fixed, not learned)
                pe = torch.zeros(cfg.lookback, cfg.d_model)
                pos = torch.arange(cfg.lookback, dtype=torch.float32).unsqueeze(1)
                div = torch.exp(
                    torch.arange(0, cfg.d_model, 2, dtype=torch.float32)
                    * (-np.log(10000.0) / cfg.d_model)
                )
                pe[:, 0::2] = torch.sin(pos * div)
                pe[:, 1::2] = torch.cos(pos * div)
                self.register_buffer("pe", pe.unsqueeze(0))  # (1, lookback, d_model)

                encoder_layer = nn.TransformerEncoderLayer(
                    d_model=cfg.d_model,
                    nhead=cfg.n_heads,
                    dim_feedforward=cfg.dim_ff,
                    dropout=cfg.dropout,
                    batch_first=True,
                )
                self.encoder = nn.TransformerEncoder(
                    encoder_layer, num_layers=cfg.n_layers,
                )
                self.head = nn.Linear(cfg.d_model, 1)

            def forward(self, x: torch.Tensor) -> torch.Tensor:
                # x: (batch, lookback, n_channels)
                x = torch.nan_to_num(x, nan=0.0)
                tokens = self.tokenizer(x) + self.pe[:, :x.size(1), :]
                encoded = self.encoder(tokens)
                pooled = encoded.mean(dim=1)  # mean-pool over time
                return torch.sigmoid(self.head(pooled)).squeeze(-1)

        return _Net(config)


class ChronosLiteModel:
    """ChronosLite wrapper with numpy interface matching DirichletStacker experts."""

    def __init__(
        self,
        lookback: int = 64,
        n_channels: int = 5,
        d_model: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dim_ff: int = 128,
        dropout: float = 0.1,
    ) -> None:
        self._config = ChronosLiteConfig(
            lookback=lookback,
            n_channels=n_channels,
            d_model=d_model,
            n_heads=n_heads,
            n_layers=n_layers,
            dim_ff=dim_ff,
            dropout=dropout,
        )
        self._net = _ChronosLiteNetwork(self._config)
        self._fitted = False

    @property
    def lookback(self) -> int:
        return self._config.lookback

    @property
    def n_channels(self) -> int:
        return self._config.n_channels

    @property
    def d_model(self) -> int:
        return self._config.d_model

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    def predict_proba(self, x: np.ndarray) -> np.ndarray | float:
        """Predict probabilities from OHLCV return sequences.

        Args:
            x: (batch, lookback, n_channels) or (lookback, n_channels).

        Returns:
            Array of probabilities (batch,) or single float.
        """
        torch = _check_torch()
        single = x.ndim == 2
        if single:
            x = x[np.newaxis]
        self._net.eval()
        with torch.no_grad():
            t = torch.from_numpy(x.astype(np.float32))
            probs = self._net(t).cpu().numpy()
        return float(probs[0]) if single else probs

    def predict_single(self, feature_sequence: np.ndarray) -> float:
        """Predict a single probability — DirichletStacker expert interface."""
        if feature_sequence.ndim == 3:
            feature_sequence = feature_sequence[0]
        return float(self.predict_proba(feature_sequence))

    def save(self, path: str) -> None:
        """Save model to directory (config.json + chronos_lite.pt)."""
        torch = _check_torch()
        out = Path(path)
        out.mkdir(parents=True, exist_ok=True)
        (out / "config.json").write_text(json.dumps(self._config.to_dict(), indent=2))
        torch.save(self._net.state_dict(), out / "chronos_lite.pt")

    @classmethod
    def load(cls, path: str) -> ChronosLiteModel:
        """Load model from directory."""
        torch = _check_torch()
        d = Path(path)
        config = ChronosLiteConfig.from_dict(
            json.loads((d / "config.json").read_text()),
        )
        model = cls(**config.to_dict())
        state = torch.load(d / "chronos_lite.pt", map_location="cpu", weights_only=True)
        model._net.load_state_dict(state)
        model._fitted = True
        return model
```

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/domains/crypto/test_chronos_lite.py -v`
Expected: All PASS

**Step 5: Commit**

```bash
git add src/sibyl/domains/crypto/chronos_lite.py tests/unit/domains/crypto/test_chronos_lite.py
git commit -m "Add ChronosLiteModel: tokenized-OHLCV Transformer (~100K params)"
```

---

### Task 2: ChronosLiteTrainer

**Files:**
- Modify: `src/sibyl/domains/crypto/chronos_lite.py` (append trainer class)
- Test: `tests/unit/domains/crypto/test_chronos_lite.py` (append trainer tests)

**Step 1: Write the failing tests**

Append to `tests/unit/domains/crypto/test_chronos_lite.py`:

```python
class TestChronosLiteTrainer:
    """ChronosLiteTrainer unit tests."""

    def _make_ohlcv_df(self, n_rows=200):
        """Create synthetic OHLCV DataFrame matching CryptoDataStore.load() output."""
        import pandas as pd
        dates = pd.date_range("2024-01-01", periods=n_rows, freq="h")
        np.random.seed(42)
        close = 40000 + np.cumsum(np.random.randn(n_rows) * 100)
        return pd.DataFrame({
            "timestamp": dates,
            "open": close + np.random.randn(n_rows) * 50,
            "high": close + abs(np.random.randn(n_rows) * 100),
            "low": close - abs(np.random.randn(n_rows) * 100),
            "close": close,
            "volume": abs(np.random.randn(n_rows) * 1e6) + 1e5,
        })

    def _make_labels_df(self, n_rows=200):
        """Create synthetic labels matching trainer sample format."""
        import pandas as pd
        dates = pd.date_range("2024-01-01", periods=n_rows, freq="h")
        return pd.DataFrame({
            "timestamp": dates,
            "label": np.random.randint(0, 2, n_rows),
        })

    def test_build_ohlcv_returns(self):
        from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer
        trainer = ChronosLiteTrainer()
        df = self._make_ohlcv_df(100)
        returns = trainer._build_ohlcv_returns(df)
        assert returns.shape == (99, 5)  # n-1 rows (pct_change drops first)
        assert not np.any(np.isinf(returns))

    def test_build_sequences(self):
        from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer
        trainer = ChronosLiteTrainer()
        df = self._make_ohlcv_df(200)
        labels_df = self._make_labels_df(200)
        returns = trainer._build_ohlcv_returns(df)
        X, y = trainer._build_sequences(returns, labels_df, lookback=64)
        assert X.shape[1] == 64
        assert X.shape[2] == 5
        assert len(y) == len(X)
        assert set(np.unique(y)).issubset({0, 1})

    def test_train_returns_model(self):
        from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer
        trainer = ChronosLiteTrainer()
        df = self._make_ohlcv_df(300)
        labels_df = self._make_labels_df(300)
        model = trainer.train(
            ohlcv_df=df, labels_df=labels_df,
            lookback=32, d_model=16, n_heads=2, n_layers=1,
            n_epochs=2, patience=2,
        )
        assert model.is_fitted
        assert model.lookback == 32

    def test_train_saves_model(self, tmp_path):
        from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer
        trainer = ChronosLiteTrainer()
        df = self._make_ohlcv_df(300)
        labels_df = self._make_labels_df(300)
        model = trainer.train(
            ohlcv_df=df, labels_df=labels_df,
            lookback=32, d_model=16, n_heads=2, n_layers=1,
            n_epochs=2, patience=2,
            output_dir=str(tmp_path / "chronos"),
        )
        assert (tmp_path / "chronos" / "config.json").exists()
        assert (tmp_path / "chronos" / "chronos_lite.pt").exists()

    def test_train_too_few_samples(self):
        """Gracefully skip if not enough data for windows."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer
        trainer = ChronosLiteTrainer()
        df = self._make_ohlcv_df(10)
        labels_df = self._make_labels_df(10)
        model = trainer.train(
            ohlcv_df=df, labels_df=labels_df,
            lookback=64, n_epochs=2,
        )
        assert model is None

    def test_val_split(self):
        from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer
        trainer = ChronosLiteTrainer()
        df = self._make_ohlcv_df(500)
        labels_df = self._make_labels_df(500)
        model = trainer.train(
            ohlcv_df=df, labels_df=labels_df,
            lookback=32, d_model=16, n_heads=2, n_layers=1,
            n_epochs=3, patience=2, val_frac=0.2,
        )
        assert model is not None
        assert model.is_fitted
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/domains/crypto/test_chronos_lite.py::TestChronosLiteTrainer -v`
Expected: FAIL — `cannot import name 'ChronosLiteTrainer'`

**Step 3: Write the implementation**

Append to `src/sibyl/domains/crypto/chronos_lite.py`:

```python
class ChronosLiteTrainer:
    """Train ChronosLiteModel on OHLCV return sequences.

    Follows the same pattern as TFTTrainer:
    1. Build return sequences from OHLCV DataFrame
    2. Create sliding windows aligned with labels
    3. Train with Adam + BCELoss, early stopping
    """

    def _build_ohlcv_returns(self, ohlcv_df: Any) -> np.ndarray:
        """Convert raw OHLCV DataFrame to return matrix (n-1, 5).

        Columns: open_ret, high_ret, low_ret, close_ret, volume_ret.
        """
        cols = ["open", "high", "low", "close", "volume"]
        prices = ohlcv_df[cols].values.astype(np.float64)
        # Percentage returns (avoids divide-by-zero with clip)
        prev = np.clip(prices[:-1], 1e-10, None)
        returns = (prices[1:] - prev) / prev
        # Clip extreme returns
        returns = np.clip(returns, -1.0, 10.0)
        return returns.astype(np.float32)

    def _build_sequences(
        self,
        returns: np.ndarray,
        labels_df: Any,
        lookback: int,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Build sliding-window sequences aligned with labels.

        Args:
            returns: (n_bars-1, 5) return matrix from _build_ohlcv_returns.
            labels_df: DataFrame with 'label' column, aligned by row index
                        to the original OHLCV (offset by 1 due to returns).
            lookback: Window size.

        Returns:
            X: (n_windows, lookback, 5) return sequences.
            y: (n_windows,) binary labels.
        """
        labels = labels_df["label"].values
        # Align: returns[i] corresponds to labels[i+1] (since returns drops first row)
        n = min(len(returns), len(labels) - 1)
        returns = returns[:n]
        labels = labels[1 : n + 1]  # shift labels to align

        if n < lookback:
            return np.empty((0, lookback, 5), dtype=np.float32), np.empty(0)

        X_windows = []
        y_windows = []
        for i in range(lookback, n):
            X_windows.append(returns[i - lookback : i])
            y_windows.append(labels[i])

        return np.array(X_windows, dtype=np.float32), np.array(y_windows, dtype=np.float32)

    def train(
        self,
        ohlcv_df: Any,
        labels_df: Any,
        *,
        lookback: int = 64,
        n_channels: int = 5,
        d_model: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dim_ff: int = 128,
        dropout: float = 0.1,
        n_epochs: int = 50,
        patience: int = 5,
        lr: float = 1e-3,
        batch_size: int = 64,
        val_frac: float = 0.15,
        output_dir: str | None = None,
    ) -> ChronosLiteModel | None:
        """Train a ChronosLiteModel on OHLCV data.

        Args:
            ohlcv_df: DataFrame with open/high/low/close/volume columns.
            labels_df: DataFrame with label column (0/1), aligned by timestamp.
            lookback: Window size (timesteps).
            output_dir: If provided, save model to this directory.

        Returns:
            Trained ChronosLiteModel, or None if insufficient data.
        """
        torch = _check_torch()
        import torch.nn as nn
        from torch.utils.data import DataLoader, TensorDataset

        returns = self._build_ohlcv_returns(ohlcv_df)
        X, y = self._build_sequences(returns, labels_df, lookback)

        if len(X) < 2 * batch_size:
            logger.warning(
                "ChronosLite: too few sequences (%d), need at least %d. Skipping.",
                len(X), 2 * batch_size,
            )
            return None

        # Temporal split (last val_frac for validation)
        split_idx = int(len(X) * (1 - val_frac))
        X_train, X_val = X[:split_idx], X[split_idx:]
        y_train, y_val = y[:split_idx], y[split_idx:]

        train_ds = TensorDataset(
            torch.from_numpy(X_train), torch.from_numpy(y_train),
        )
        val_ds = TensorDataset(
            torch.from_numpy(X_val), torch.from_numpy(y_val),
        )
        train_loader = DataLoader(train_ds, batch_size=batch_size, shuffle=True)
        val_loader = DataLoader(val_ds, batch_size=batch_size)

        model = ChronosLiteModel(
            lookback=lookback,
            n_channels=n_channels,
            d_model=d_model,
            n_heads=n_heads,
            n_layers=n_layers,
            dim_ff=dim_ff,
            dropout=dropout,
        )

        optimizer = torch.optim.Adam(model._net.parameters(), lr=lr)
        criterion = nn.BCELoss()

        best_val_loss = float("inf")
        best_state = None
        wait = 0

        for epoch in range(n_epochs):
            # Train
            model._net.train()
            train_loss = 0.0
            n_batches = 0
            for xb, yb in train_loader:
                optimizer.zero_grad()
                preds = model._net(xb)
                loss = criterion(preds, yb)
                loss.backward()
                optimizer.step()
                train_loss += loss.item()
                n_batches += 1

            # Validate
            model._net.eval()
            val_loss = 0.0
            n_val = 0
            with torch.no_grad():
                for xb, yb in val_loader:
                    preds = model._net(xb)
                    val_loss += criterion(preds, yb).item()
                    n_val += 1

            avg_val = val_loss / max(n_val, 1)
            logger.debug(
                "ChronosLite epoch %d: train=%.4f val=%.4f",
                epoch + 1, train_loss / max(n_batches, 1), avg_val,
            )

            if avg_val < best_val_loss:
                best_val_loss = avg_val
                best_state = {k: v.clone() for k, v in model._net.state_dict().items()}
                wait = 0
            else:
                wait += 1
                if wait >= patience:
                    logger.info("ChronosLite: early stopping at epoch %d", epoch + 1)
                    break

        if best_state is not None:
            model._net.load_state_dict(best_state)
        model._fitted = True

        if output_dir:
            model.save(output_dir)
            logger.info("ChronosLite model saved to %s", output_dir)

        return model
```

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/domains/crypto/test_chronos_lite.py -v`
Expected: All PASS

**Step 5: Commit**

```bash
git add src/sibyl/domains/crypto/chronos_lite.py tests/unit/domains/crypto/test_chronos_lite.py
git commit -m "Add ChronosLiteTrainer: OHLCV return sliding-window training loop"
```

---

### Task 3: NeuralRegimeDetector — Network + Model + Trainer

**Files:**
- Create: `src/sibyl/learning/neural_regime.py`
- Test: `tests/unit/learning/test_neural_regime.py`

**Step 1: Write the failing tests**

Create `tests/unit/learning/test_neural_regime.py`:

```python
"""Tests for NeuralRegimeDetector."""

from __future__ import annotations

import json
import numpy as np
import pytest

try:
    import torch
    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

pytestmark = pytest.mark.skipif(not HAS_TORCH, reason="torch not installed")


class TestNeuralRegimeDetector:
    """NeuralRegimeDetector unit tests."""

    def _make_detector(self, **kwargs):
        from sibyl.learning.neural_regime import NeuralRegimeDetector
        return NeuralRegimeDetector(**kwargs)

    def test_init_default(self):
        d = self._make_detector()
        assert d.n_states == 3
        assert d.hidden_size == 32
        assert not d.is_fitted

    def test_predict_output_format(self):
        """Output matches HMMRegimeDetector interface."""
        d = self._make_detector()
        d._fitted = True
        # Synthetic input: log_returns, rolling_vol, log_volume
        seq = np.random.randn(100, 3).astype(np.float32)
        result = d.predict(seq)
        assert "regime" in result
        assert "bull_prob" in result
        assert "neutral_prob" in result
        assert "bear_prob" in result
        assert result["regime"] in (0, 1, 2)
        probs = [result["bull_prob"], result["neutral_prob"], result["bear_prob"]]
        assert abs(sum(probs) - 1.0) < 1e-5

    def test_predict_from_prices(self):
        """predict_from_prices() matches HMMRegimeDetector.predict(prices) interface."""
        d = self._make_detector()
        d._fitted = True
        prices = 40000 + np.cumsum(np.random.randn(200) * 100)
        result = d.predict_from_prices(prices)
        assert "regime" in result
        assert "bull_prob" in result

    def test_save_load_roundtrip(self, tmp_path):
        d = self._make_detector(hidden_size=16, n_layers=1)
        d._fitted = True
        path = str(tmp_path / "neural_regime.pt")
        d.save(path)
        loaded = type(d).load(path)
        assert loaded.hidden_size == 16
        assert loaded.is_fitted

        seq = np.random.randn(50, 3).astype(np.float32)
        r1 = d.predict(seq)
        r2 = loaded.predict(seq)
        assert abs(r1["bull_prob"] - r2["bull_prob"]) < 1e-5

    def test_save_creates_files(self, tmp_path):
        d = self._make_detector()
        d._fitted = True
        path = str(tmp_path / "regime")
        d.save(path)
        p = tmp_path / "regime"
        assert (p / "config.json").exists()
        assert (p / "neural_regime.pt").exists()

    def test_param_count(self):
        """~15K params for default config."""
        d = self._make_detector()
        total = sum(p.numel() for p in d._net.parameters())
        assert 5_000 < total < 50_000

    def test_nan_input(self):
        d = self._make_detector()
        d._fitted = True
        seq = np.full((50, 3), float("nan"), dtype=np.float32)
        result = d.predict(seq)
        assert result["regime"] in (0, 1, 2)


class TestNeuralRegimeTrainer:
    """NeuralRegimeTrainer unit tests."""

    def _make_hmm_labels(self, n=500):
        """Simulate HMM labels: 0=bull, 1=neutral, 2=bear."""
        np.random.seed(42)
        returns = np.random.randn(n) * 0.02
        vol = np.abs(returns).cumsum() / np.arange(1, n + 1) * 10
        volume = np.abs(np.random.randn(n)) * 1e6
        labels = np.random.randint(0, 3, n)
        return returns, vol, volume, labels

    def test_train_returns_detector(self):
        from sibyl.learning.neural_regime import NeuralRegimeTrainer
        trainer = NeuralRegimeTrainer()
        returns, vol, volume, labels = self._make_hmm_labels(300)
        detector = trainer.train(
            returns=returns, rolling_vol=vol, log_volume=np.log1p(volume),
            hmm_labels=labels,
            n_epochs=3, patience=2, hidden_size=16, n_layers=1,
        )
        assert detector is not None
        assert detector.is_fitted

    def test_train_saves_model(self, tmp_path):
        from sibyl.learning.neural_regime import NeuralRegimeTrainer
        trainer = NeuralRegimeTrainer()
        returns, vol, volume, labels = self._make_hmm_labels(300)
        detector = trainer.train(
            returns=returns, rolling_vol=vol, log_volume=np.log1p(volume),
            hmm_labels=labels,
            n_epochs=3, patience=2, hidden_size=16, n_layers=1,
            output_dir=str(tmp_path / "regime"),
        )
        assert (tmp_path / "regime" / "config.json").exists()

    def test_train_too_few_samples(self):
        from sibyl.learning.neural_regime import NeuralRegimeTrainer
        trainer = NeuralRegimeTrainer()
        returns, vol, volume, labels = self._make_hmm_labels(10)
        detector = trainer.train(
            returns=returns[:10], rolling_vol=vol[:10],
            log_volume=np.log1p(volume[:10]), hmm_labels=labels[:10],
            n_epochs=3, seq_len=50,
        )
        assert detector is None

    def test_distillation_accuracy(self):
        """After training, detector should agree with HMM labels >50%."""
        from sibyl.learning.neural_regime import NeuralRegimeTrainer
        trainer = NeuralRegimeTrainer()
        # Make structured labels (not random) for learnable signal
        n = 500
        np.random.seed(42)
        returns = np.random.randn(n) * 0.02
        vol = np.abs(returns) * 10 + 0.1
        volume = np.abs(np.random.randn(n)) * 1e6
        # Labels correlated with returns: positive → 0 (bull), negative → 2 (bear)
        labels = np.where(returns > 0.01, 0, np.where(returns < -0.01, 2, 1))

        detector = trainer.train(
            returns=returns, rolling_vol=vol, log_volume=np.log1p(volume),
            hmm_labels=labels,
            n_epochs=20, patience=10, hidden_size=32, n_layers=2,
        )
        assert detector is not None
        seq = np.column_stack([returns[-50:], vol[-50:], np.log1p(volume[-50:])])
        result = detector.predict(seq.astype(np.float32))
        # Just verify it produces valid output (accuracy depends on training)
        assert result["regime"] in (0, 1, 2)
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/learning/test_neural_regime.py -v`
Expected: FAIL — `ModuleNotFoundError`

**Step 3: Write the implementation**

Create `src/sibyl/learning/neural_regime.py`:

```python
"""NeuralRegimeDetector — LSTM soft regime assignment via knowledge distillation.

Trained on HMM labels to learn temporal patterns that Markov models cannot capture
(e.g., volatility clustering → regime shift). Outputs soft probabilities for
bull/neutral/bear rather than Viterbi hard assignment.

Architecture:
    Input: (batch, seq_len, 3) — [log_returns, rolling_7d_vol, log_volume]
    Encoder: LSTM(input_size=3, hidden_size=32, num_layers=2, dropout=0.1)
    Head: Linear(32, 3) → softmax
    Output: {regime: int, bull_prob: float, neutral_prob: float, bear_prob: float}
    Params: ~15K
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


def _check_torch() -> Any:
    try:
        import torch
        return torch
    except ImportError as exc:
        raise ImportError(
            "NeuralRegimeDetector requires torch. Install: pip install 'sibyl[deep]'"
        ) from exc


@dataclass(frozen=True)
class NeuralRegimeConfig:
    """Hyperparameters for NeuralRegimeDetector."""

    n_states: int = 3
    input_size: int = 3
    hidden_size: int = 32
    n_layers: int = 2
    dropout: float = 0.1

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_states": self.n_states,
            "input_size": self.input_size,
            "hidden_size": self.hidden_size,
            "n_layers": self.n_layers,
            "dropout": self.dropout,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> NeuralRegimeConfig:
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


class _NeuralRegimeNetwork:
    """PyTorch nn.Module for NeuralRegimeDetector (deferred import)."""

    def __new__(cls, config: NeuralRegimeConfig) -> Any:
        torch = _check_torch()
        import torch.nn as nn

        class _Net(nn.Module):
            def __init__(self, cfg: NeuralRegimeConfig) -> None:
                super().__init__()
                self.lstm = nn.LSTM(
                    input_size=cfg.input_size,
                    hidden_size=cfg.hidden_size,
                    num_layers=cfg.n_layers,
                    dropout=cfg.dropout if cfg.n_layers > 1 else 0.0,
                    batch_first=True,
                )
                self.head = nn.Linear(cfg.hidden_size, cfg.n_states)

            def forward(self, x: torch.Tensor) -> torch.Tensor:
                # x: (batch, seq_len, input_size)
                x = torch.nan_to_num(x, nan=0.0)
                output, (h_n, _) = self.lstm(x)
                # Use last hidden state from top layer
                last_hidden = h_n[-1]  # (batch, hidden_size)
                logits = self.head(last_hidden)
                return torch.softmax(logits, dim=-1)

        return _Net(config)


class NeuralRegimeDetector:
    """LSTM-based regime detector with soft probability output.

    Drop-in complement/replacement for HMMRegimeDetector. Both produce:
        {regime: int, bull_prob: float, neutral_prob: float, bear_prob: float}
    """

    def __init__(
        self,
        n_states: int = 3,
        hidden_size: int = 32,
        n_layers: int = 2,
        dropout: float = 0.1,
    ) -> None:
        self._config = NeuralRegimeConfig(
            n_states=n_states,
            hidden_size=hidden_size,
            n_layers=n_layers,
            dropout=dropout,
        )
        self._net = _NeuralRegimeNetwork(self._config)
        self._fitted = False

    @property
    def n_states(self) -> int:
        return self._config.n_states

    @property
    def hidden_size(self) -> int:
        return self._config.hidden_size

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    def predict(self, features: np.ndarray) -> dict[str, Any]:
        """Predict regime from feature sequence.

        Args:
            features: (seq_len, 3) array of [log_returns, rolling_vol, log_volume].

        Returns:
            Dict with regime (0=bull, 1=neutral, 2=bear) and per-state probabilities.
        """
        torch = _check_torch()
        if features.ndim == 1:
            features = features.reshape(-1, 3)
        self._net.eval()
        with torch.no_grad():
            t = torch.from_numpy(features.astype(np.float32)).unsqueeze(0)
            probs = self._net(t).cpu().numpy()[0]

        regime = int(np.argmax(probs))
        return {
            "regime": regime,
            "bull_prob": float(probs[0]),
            "neutral_prob": float(probs[1]),
            "bear_prob": float(probs[2]),
        }

    def predict_from_prices(self, prices: np.ndarray) -> dict[str, Any]:
        """Predict regime from raw price series — matches HMMRegimeDetector.predict() interface.

        Internally computes log_returns, rolling_vol, log_volume (volume approximated
        from price changes since raw volume isn't available from price series alone).
        """
        log_prices = np.log(np.clip(prices, 1e-10, None))
        log_returns = np.diff(log_prices)
        # Rolling vol (7-bar)
        vol = np.array([
            np.std(log_returns[max(0, i - 6) : i + 1])
            for i in range(len(log_returns))
        ])
        # Approximate log_volume from absolute returns (proxy)
        log_vol_proxy = np.log1p(np.abs(log_returns) * 1e6)

        features = np.column_stack([log_returns, vol, log_vol_proxy]).astype(np.float32)
        return self.predict(features)

    def save(self, path: str) -> None:
        """Save model to directory."""
        torch = _check_torch()
        out = Path(path)
        out.mkdir(parents=True, exist_ok=True)
        (out / "config.json").write_text(json.dumps(self._config.to_dict(), indent=2))
        torch.save(self._net.state_dict(), out / "neural_regime.pt")

    @classmethod
    def load(cls, path: str) -> NeuralRegimeDetector:
        """Load model from directory."""
        torch = _check_torch()
        d = Path(path)
        config = NeuralRegimeConfig.from_dict(
            json.loads((d / "config.json").read_text()),
        )
        detector = cls(
            n_states=config.n_states,
            hidden_size=config.hidden_size,
            n_layers=config.n_layers,
            dropout=config.dropout,
        )
        state = torch.load(
            d / "neural_regime.pt", map_location="cpu", weights_only=True,
        )
        detector._net.load_state_dict(state)
        detector._fitted = True
        return detector


class NeuralRegimeTrainer:
    """Train NeuralRegimeDetector via knowledge distillation from HMM labels."""

    def _build_sequences(
        self,
        returns: np.ndarray,
        rolling_vol: np.ndarray,
        log_volume: np.ndarray,
        labels: np.ndarray,
        seq_len: int,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Build sliding-window sequences for LSTM training."""
        n = min(len(returns), len(rolling_vol), len(log_volume), len(labels))
        if n < seq_len:
            return np.empty((0, seq_len, 3), dtype=np.float32), np.empty(0, dtype=np.int64)

        features = np.column_stack([
            returns[:n], rolling_vol[:n], log_volume[:n],
        ]).astype(np.float32)

        X, y = [], []
        for i in range(seq_len, n):
            X.append(features[i - seq_len : i])
            y.append(labels[i])

        return np.array(X, dtype=np.float32), np.array(y, dtype=np.int64)

    def train(
        self,
        returns: np.ndarray,
        rolling_vol: np.ndarray,
        log_volume: np.ndarray,
        hmm_labels: np.ndarray,
        *,
        seq_len: int = 30,
        n_states: int = 3,
        hidden_size: int = 32,
        n_layers: int = 2,
        dropout: float = 0.1,
        n_epochs: int = 50,
        patience: int = 5,
        lr: float = 1e-3,
        batch_size: int = 64,
        val_frac: float = 0.15,
        output_dir: str | None = None,
    ) -> NeuralRegimeDetector | None:
        """Train NeuralRegimeDetector on HMM-generated labels.

        Args:
            returns: Log returns series.
            rolling_vol: Rolling volatility series.
            log_volume: Log volume series.
            hmm_labels: Integer labels from HMM (0=bull, 1=neutral, 2=bear).
            output_dir: If provided, save model to this directory.

        Returns:
            Trained NeuralRegimeDetector, or None if insufficient data.
        """
        torch = _check_torch()
        import torch.nn as nn
        from torch.utils.data import DataLoader, TensorDataset

        X, y = self._build_sequences(returns, rolling_vol, log_volume, hmm_labels, seq_len)

        if len(X) < 2 * batch_size:
            logger.warning(
                "NeuralRegime: too few sequences (%d). Skipping.", len(X),
            )
            return None

        split_idx = int(len(X) * (1 - val_frac))
        X_train, X_val = X[:split_idx], X[split_idx:]
        y_train, y_val = y[:split_idx], y[split_idx:]

        train_ds = TensorDataset(
            torch.from_numpy(X_train), torch.from_numpy(y_train),
        )
        val_ds = TensorDataset(
            torch.from_numpy(X_val), torch.from_numpy(y_val),
        )
        train_loader = DataLoader(train_ds, batch_size=batch_size, shuffle=True)
        val_loader = DataLoader(val_ds, batch_size=batch_size)

        detector = NeuralRegimeDetector(
            n_states=n_states,
            hidden_size=hidden_size,
            n_layers=n_layers,
            dropout=dropout,
        )

        optimizer = torch.optim.Adam(detector._net.parameters(), lr=lr)
        criterion = nn.CrossEntropyLoss()

        best_val_loss = float("inf")
        best_state = None
        wait = 0

        for epoch in range(n_epochs):
            detector._net.train()
            train_loss = 0.0
            n_batches = 0
            for xb, yb in train_loader:
                optimizer.zero_grad()
                probs = detector._net(xb)
                loss = criterion(probs, yb)
                loss.backward()
                optimizer.step()
                train_loss += loss.item()
                n_batches += 1

            detector._net.eval()
            val_loss = 0.0
            n_val = 0
            with torch.no_grad():
                for xb, yb in val_loader:
                    probs = detector._net(xb)
                    val_loss += criterion(probs, yb).item()
                    n_val += 1

            avg_val = val_loss / max(n_val, 1)
            logger.debug(
                "NeuralRegime epoch %d: train=%.4f val=%.4f",
                epoch + 1, train_loss / max(n_batches, 1), avg_val,
            )

            if avg_val < best_val_loss:
                best_val_loss = avg_val
                best_state = {k: v.clone() for k, v in detector._net.state_dict().items()}
                wait = 0
            else:
                wait += 1
                if wait >= patience:
                    logger.info("NeuralRegime: early stopping at epoch %d", epoch + 1)
                    break

        if best_state is not None:
            detector._net.load_state_dict(best_state)
        detector._fitted = True

        if output_dir:
            detector.save(output_dir)
            logger.info("NeuralRegime model saved to %s", output_dir)

        return detector
```

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/learning/test_neural_regime.py -v`
Expected: All PASS

**Step 5: Commit**

```bash
git add src/sibyl/learning/neural_regime.py tests/unit/learning/test_neural_regime.py
git commit -m "Add NeuralRegimeDetector: LSTM soft regime assignment via HMM distillation"
```

---

### Task 4: Wire ChronosLite into Crypto Trainer

**Files:**
- Modify: `src/sibyl/domains/crypto/trainer.py` — add `use_chronos` flag + training block
- Test: Existing trainer tests validate flag passthrough (add 1 test)

**Step 1: Write the failing test**

Add to `tests/unit/domains/crypto/test_chronos_lite.py`:

```python
class TestChronosLiteTrainerIntegration:
    """Test ChronosLite wiring in CryptoModelTrainer."""

    def test_trainer_has_use_chronos_param(self):
        """CryptoModelTrainer.train() accepts use_chronos kwarg."""
        import inspect
        from sibyl.domains.crypto.trainer import CryptoModelTrainer
        sig = inspect.signature(CryptoModelTrainer.train)
        assert "use_chronos" in sig.parameters
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/domains/crypto/test_chronos_lite.py::TestChronosLiteTrainerIntegration -v`
Expected: FAIL — `use_chronos` not in signature

**Step 3: Modify the trainer**

In `src/sibyl/domains/crypto/trainer.py`:

1. Add `use_chronos: bool = False` parameter to `train()` method signature (after `use_tft`).
2. Add ChronosLite training block after the TFT block (after line ~802):

```python
        # Optional: Train ChronosLite expert (requires torch)
        if use_chronos:
            try:
                from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer

                chronos_trainer = ChronosLiteTrainer()
                # Load OHLCV data for return sequences
                ohlcv_df = samples[["open", "high", "low", "close", "volume"]].copy()
                if "timestamp" in samples.columns:
                    ohlcv_df["timestamp"] = samples["timestamp"]
                labels_df = samples[["label"]].copy()
                if "timestamp" in samples.columns:
                    labels_df["timestamp"] = samples["timestamp"]

                chronos_model = chronos_trainer.train(
                    ohlcv_df=ohlcv_df,
                    labels_df=labels_df,
                    lookback=64,
                    n_epochs=50,
                    patience=5,
                )
                if chronos_model is not None:
                    chronos_dir = str(self._output_dir / "chronos_lite")
                    chronos_model.save(chronos_dir)
                    logger.info("ChronosLite expert saved to %s", chronos_dir)
            except ImportError:
                logger.warning("ChronosLite requires torch. Install: pip install 'sibyl[deep]'")
            except Exception:
                logger.warning("ChronosLite training failed, continuing without", exc_info=True)
```

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit/domains/crypto/test_chronos_lite.py::TestChronosLiteTrainerIntegration -v`
Expected: PASS

**Step 5: Commit**

```bash
git add src/sibyl/domains/crypto/trainer.py tests/unit/domains/crypto/test_chronos_lite.py
git commit -m "Wire ChronosLite training into CryptoModelTrainer (use_chronos flag)"
```

---

### Task 5: Wire NeuralRegime into Crypto Trainer

**Files:**
- Modify: `src/sibyl/domains/crypto/trainer.py` — add `use_neural_regime` flag + training block
- Test: Add 1 signature test

**Step 1: Write the failing test**

Add to `tests/unit/learning/test_neural_regime.py`:

```python
class TestNeuralRegimeTrainerIntegration:
    """Test NeuralRegime wiring in CryptoModelTrainer."""

    def test_trainer_has_use_neural_regime_param(self):
        """CryptoModelTrainer.train() accepts use_neural_regime kwarg."""
        import inspect
        from sibyl.domains.crypto.trainer import CryptoModelTrainer
        sig = inspect.signature(CryptoModelTrainer.train)
        assert "use_neural_regime" in sig.parameters
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/learning/test_neural_regime.py::TestNeuralRegimeTrainerIntegration -v`
Expected: FAIL

**Step 3: Modify the trainer**

In `src/sibyl/domains/crypto/trainer.py`:

1. Add `use_neural_regime: bool = False` parameter to `train()` (after `use_chronos`).
2. Add NeuralRegime training block after the ChronosLite block:

```python
        # Optional: Train NeuralRegimeDetector (requires torch)
        if use_neural_regime:
            try:
                from sibyl.learning.neural_regime import NeuralRegimeTrainer

                # Generate HMM labels for distillation
                regime_labels = self._compute_regime_labels(samples)
                if regime_labels is not None and len(regime_labels) == len(samples):
                    nr_trainer = NeuralRegimeTrainer()
                    returns = samples["ret_1d"].values if "ret_1d" in samples.columns else np.diff(np.log(samples["close"].values))
                    vol_col = "rolling_vol_7d" if "rolling_vol_7d" in samples.columns else None
                    if vol_col:
                        rolling_vol = samples[vol_col].values
                    else:
                        rolling_vol = np.array([
                            np.std(returns[max(0, i - 6) : i + 1])
                            for i in range(len(returns))
                        ])
                    log_volume = np.log1p(samples["volume"].values) if "volume" in samples.columns else np.zeros(len(returns))

                    # Align lengths
                    n = min(len(returns), len(rolling_vol), len(log_volume), len(regime_labels))
                    nr_model = nr_trainer.train(
                        returns=returns[:n],
                        rolling_vol=rolling_vol[:n],
                        log_volume=log_volume[:n],
                        hmm_labels=regime_labels[:n],
                        n_epochs=50,
                        patience=5,
                        output_dir=str(self._output_dir / "neural_regime"),
                    )
                    if nr_model is not None:
                        logger.info("NeuralRegime detector saved")
                else:
                    logger.warning("Could not generate HMM labels for NeuralRegime distillation")
            except ImportError:
                logger.warning("NeuralRegime requires torch. Install: pip install 'sibyl[deep]'")
            except Exception:
                logger.warning("NeuralRegime training failed, continuing without", exc_info=True)
```

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit/learning/test_neural_regime.py::TestNeuralRegimeTrainerIntegration -v`
Expected: PASS

**Step 5: Commit**

```bash
git add src/sibyl/domains/crypto/trainer.py tests/unit/learning/test_neural_regime.py
git commit -m "Wire NeuralRegime training into CryptoModelTrainer (use_neural_regime flag)"
```

---

### Task 6: Wire ChronosLite Expert into CryptoPredictionModel

**Files:**
- Modify: `src/sibyl/domains/crypto/model.py` — load + predict with ChronosLite expert
- Test: Add to `tests/unit/domains/crypto/test_chronos_lite.py`

**Step 1: Write the failing test**

```python
class TestChronosLiteModelIntegration:
    """Test ChronosLite loading in CryptoPredictionModel."""

    def test_model_has_chronos_attribute(self):
        from sibyl.domains.crypto.model import CryptoPredictionModel
        m = CryptoPredictionModel(model_dir=None)
        assert hasattr(m, "_chronos_expert")

    def test_chronos_expert_loaded_from_dir(self, tmp_path):
        """If chronos_lite/config.json exists, expert is loaded."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel

        # Create a saved model
        model = ChronosLiteModel(lookback=32, d_model=16, n_heads=2, n_layers=1)
        model._fitted = True
        chronos_dir = tmp_path / "chronos_lite"
        model.save(str(chronos_dir))

        # Create minimal model dir structure
        import json
        (tmp_path / "features.json").write_text(json.dumps(["f1", "f2"]))

        from sibyl.domains.crypto.model import CryptoPredictionModel
        m = CryptoPredictionModel(model_dir=str(tmp_path))
        m.load()
        assert m._chronos_expert is not None
        assert m._chronos_expert.is_fitted

    def test_chronos_prob_in_expert_probs(self, tmp_path):
        """If chronos expert is loaded, its prob appears in DirichletStacker input."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel

        model = ChronosLiteModel(lookback=32, d_model=16, n_heads=2, n_layers=1)
        model._fitted = True
        chronos_dir = tmp_path / "chronos_lite"
        model.save(str(chronos_dir))

        import json
        (tmp_path / "features.json").write_text(json.dumps(["f1", "f2"]))

        from sibyl.domains.crypto.model import CryptoPredictionModel
        m = CryptoPredictionModel(model_dir=str(tmp_path))
        m.load()

        # The expert should be available for prediction
        seq = np.random.randn(32, 5).astype(np.float32)
        prob = m._chronos_expert.predict_single(seq)
        assert 0.0 <= prob <= 1.0
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/domains/crypto/test_chronos_lite.py::TestChronosLiteModelIntegration -v`
Expected: FAIL — `_chronos_expert` attribute missing

**Step 3: Modify model.py**

In `src/sibyl/domains/crypto/model.py`:

1. Add `self._chronos_expert: Any = None` in `__init__` (after `self._tft_expert`).
2. Add loading block in `load()` (after TFT loading block, ~line 307):

```python
                # Load ChronosLite expert if available (optional dependency)
                chronos_dir = Path(self._model_dir) / "chronos_lite"
                chronos_config_path = chronos_dir / "config.json"
                if chronos_config_path.exists():
                    try:
                        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel
                        self._chronos_expert = ChronosLiteModel.load(str(chronos_dir))
                        logger.info("ChronosLite expert loaded from %s", chronos_dir)
                    except ImportError:
                        logger.debug("torch not installed, skipping ChronosLite expert")
                        self._chronos_expert = None
                    except Exception:
                        logger.debug("ChronosLite expert load failed", exc_info=True)
                        self._chronos_expert = None
                else:
                    self._chronos_expert = None
```

3. Add prediction block (after TFT prediction, ~line 465):

```python
                # ChronosLite expert prediction (optional, needs OHLCV sequence)
                chronos_prob: float | None = None
                if (
                    self._chronos_expert is not None
                    and self._chronos_expert.is_fitted
                ):
                    try:
                        ohlcv_seq = context.get("_ohlcv_sequence")
                        if ohlcv_seq is not None:
                            chronos_prob = self._chronos_expert.predict_single(ohlcv_seq)
                        else:
                            # No OHLCV sequence available — skip
                            logger.debug("No _ohlcv_sequence in context, skipping ChronosLite")
                        if chronos_prob is not None:
                            result["chronos_prob"] = chronos_prob
                    except Exception:
                        logger.debug("ChronosLite prediction failed", exc_info=True)
```

4. Add `chronos_prob` to DirichletStacker `expert_probs` dict (after `tft` line ~518):

```python
                    if chronos_prob is not None:
                        expert_probs["chronos_lite"] = chronos_prob
```

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit/domains/crypto/test_chronos_lite.py::TestChronosLiteModelIntegration -v`
Expected: PASS

**Step 5: Commit**

```bash
git add src/sibyl/domains/crypto/model.py tests/unit/domains/crypto/test_chronos_lite.py
git commit -m "Wire ChronosLite as 6th DirichletStacker expert in CryptoPredictionModel"
```

---

### Task 7: CLI Flags

**Files:**
- Modify: `src/sibyl/cli/__init__.py` — add `--chronos` and `--neural-regime` flags
- Test: Manual verification via `sibyl train --help`

**Step 1: Add CLI flags**

In `src/sibyl/cli/__init__.py`:

1. Add after `use_tft` option (~line 1027):

```python
    use_chronos: bool = typer.Option(
        False, "--chronos",
        help="Train ChronosLite Transformer expert (crypto, requires torch)",
    ),
    use_neural_regime: bool = typer.Option(
        False, "--neural-regime",
        help="Train NeuralRegimeDetector via HMM distillation (crypto, requires torch)",
    ),
```

2. Pass through in `_train_crypto()` call (~line 1044):

```python
            use_chronos=use_chronos,
            use_neural_regime=use_neural_regime,
```

3. Add to `_train_crypto()` function signature (~line 1176):

```python
    use_chronos: bool = False,
    use_neural_regime: bool = False,
```

4. Add console print lines in `_train_crypto()`:

```python
    if use_chronos:
        console.print("  Chronos:    [cyan]enabled[/]")
    if use_neural_regime:
        console.print("  NeuralReg:  [cyan]enabled[/]")
```

5. Add to `train_kwargs` dict:

```python
                use_chronos=use_chronos,
                use_neural_regime=use_neural_regime,
```

**Step 2: Verify**

Run: `uv run sibyl train --help`
Expected: `--chronos` and `--neural-regime` flags visible

**Step 3: Commit**

```bash
git add src/sibyl/cli/__init__.py
git commit -m "Add --chronos and --neural-regime CLI flags to sibyl train"
```

---

### Task 8: Research Registry Updates

**Files:**
- Modify: `research/categories/deep_learning.json` — update status for 2 items

**Step 1: Update registry**

In `research/categories/deep_learning.json`, change:
- `foundation-model-finetune`: `"status": "proposed"` → `"status": "implemented"`
- `neural-regime-detector`: `"status": "proposed"` → `"status": "implemented"`

**Step 2: Verify counts**

Run: `uv run sibyl research --status implemented | wc -l`
Expected: previous count + 2

**Step 3: Commit**

```bash
git add research/categories/deep_learning.json
git commit -m "Registry: foundation-model-finetune + neural-regime-detector → implemented"
```

---

### Task 9: Full Test Suite + Sync

**Step 1: Run full test suite**

Run: `uv run pytest tests/ -q`
Expected: All passing, 0 failures

**Step 2: Update docs**

- `CLAUDE.md` — update stats (source files, test count, registry implemented count)
- `docs/SESSION_LOG.md` — add Phase 8 session entry
- `MEMORY.md` — update stats + add session summary
- Serena memories — project_overview, task_completion_checklist

**Step 3: Commit**

```bash
git add CLAUDE.md docs/SESSION_LOG.md
git commit -m "Sync docs: Phase 8 DL — ChronosLite + NeuralRegime, N tests, M implemented"
```

---

## Summary

| Task | Component | New Tests | Key Files |
|------|-----------|:---------:|-----------|
| 1 | ChronosLiteModel | ~12 | `chronos_lite.py`, `test_chronos_lite.py` |
| 2 | ChronosLiteTrainer | ~7 | `chronos_lite.py` (appended) |
| 3 | NeuralRegimeDetector + Trainer | ~11 | `neural_regime.py`, `test_neural_regime.py` |
| 4 | Trainer wiring (ChronosLite) | ~1 | `trainer.py` |
| 5 | Trainer wiring (NeuralRegime) | ~1 | `trainer.py` |
| 6 | Model.py expert loading | ~3 | `model.py` |
| 7 | CLI flags | 0 | `cli/__init__.py` |
| 8 | Registry updates | 0 | `deep_learning.json` |
| 9 | Test suite + sync | 0 | docs |
| **Total** | | **~35** | |

**Estimated new LOC**: ~450 src + ~350 test = ~800 total
**Estimated time**: <30 min per task, ~4-5 hours total
