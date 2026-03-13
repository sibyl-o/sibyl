"""KAN-XGBoost hybrid prediction model.

Combines KAN (Kolmogorov-Arnold Network) learnable B-spline activations with
XGBoost gradient boosting on residuals.  The KAN captures smooth nonlinear
structure via its B-spline basis functions, while XGBoost fits the residual
that KAN misses — boosted stumps are well-suited for piecewise/discontinuous
patterns that splines cannot represent efficiently.

    final_proba = blend * kan_proba + (1-blend) * clip(kan_proba + xgb_residual)

Reference:
    Liu, Z. et al. (2024). "KAN: Kolmogorov-Arnold Networks." arXiv:2404.19756.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    if torch is None:
        raise ImportError(
            "KANHybridModel requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


@dataclass(frozen=True)
class KANHybridConfig:
    """Configuration for the KAN-XGBoost hybrid model."""

    kan_hidden_dims: tuple[int, ...] = (32, 16)
    n_spline_knots: int = 8
    spline_order: int = 3
    xgb_n_estimators: int = 100
    xgb_max_depth: int = 4
    blend_weight: float = 0.5  # KAN weight; (1 - blend_weight) = XGB weight
    learning_rate: float = 1e-3
    n_epochs: int = 50
    dropout: float = 0.1
    seed: int = 42


class _KANLayer(_BaseModule):  # type: ignore[valid-type, misc]
    """B-spline activation layer (Kolmogorov-Arnold).

    Each edge weight is replaced by a learnable univariate function parameterised
    as a B-spline, plus a residual SiLU path for training stability.

    Parameters
    ----------
    in_features : int
        Number of input features.
    out_features : int
        Number of output features.
    n_knots : int
        Number of B-spline grid intervals.
    spline_order : int
        Polynomial order of B-spline (3 = cubic).
    """

    def __init__(
        self,
        in_features: int,
        out_features: int,
        n_knots: int = 8,
        spline_order: int = 3,
    ) -> None:
        super().__init__()
        self.in_features = in_features
        self.out_features = out_features
        self.n_knots = n_knots
        self.spline_order = spline_order

        n_bases = n_knots + spline_order
        self.n_bases = n_bases

        # Uniform knot vector on [-1, 1], extended by spline_order on each side
        h = 2.0 / n_knots
        grid = torch.linspace(
            -1.0 - spline_order * h,
            1.0 + spline_order * h,
            n_knots + 2 * spline_order + 1,
        )
        self.register_buffer("grid", grid)

        # Learnable spline coefficients: (out_features, in_features, n_bases)
        self.spline_weight = nn.Parameter(
            torch.randn(out_features, in_features, n_bases) * 0.1,
        )

        # Residual SiLU linear path for stability
        self.residual_weight = nn.Parameter(
            torch.randn(out_features, in_features) * (1.0 / in_features**0.5),
        )

    def _b_spline_basis(self, x: torch.Tensor) -> torch.Tensor:
        """Evaluate B-spline basis at *x* via Cox-de Boor recursion.

        Parameters
        ----------
        x : torch.Tensor
            Shape ``(..., in_features)``.  Clamped to ``[-1, 1]``.

        Returns
        -------
        torch.Tensor
            Shape ``(..., in_features, n_bases)``.
        """
        x = x.clamp(-1.0, 1.0)
        grid = self.grid

        x = x.unsqueeze(-1)
        n_intervals = len(grid) - 1

        bases = ((x >= grid[:-1]) & (x < grid[1:])).float()

        for k in range(1, self.spline_order + 1):
            left_num = x - grid[: n_intervals - k]
            left_den = grid[k:n_intervals] - grid[: n_intervals - k]
            left_den = left_den.clamp(min=1e-8)
            left = left_num / left_den * bases[..., :-1]

            right_num = grid[k + 1 : n_intervals + 1] - x
            right_den = grid[k + 1 : n_intervals + 1] - grid[1 : n_intervals - k + 1]
            right_den = right_den.clamp(min=1e-8)
            right = right_num / right_den * bases[..., 1:]

            bases = left + right

        return bases  # type: ignore[no-any-return]

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """``(..., in_features) -> (..., out_features)``."""
        bases = self._b_spline_basis(x)
        spline_out = torch.einsum("...ib,oib->...o", bases, self.spline_weight)
        residual_out = torch.nn.functional.silu(x) @ self.residual_weight.t()
        return spline_out + residual_out


class _KANNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Multi-layer KAN for tabular binary classification.

    Input: ``(batch, features)`` (flat, no lookback dimension).
    Output: ``(batch, 1)`` probabilities via sigmoid head.
    """

    def __init__(
        self,
        input_dim: int,
        hidden_dims: tuple[int, ...] = (32, 16),
        n_knots: int = 8,
        spline_order: int = 3,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        layers: list[nn.Module] = []

        prev_dim = input_dim
        for h_dim in hidden_dims:
            layers.append(
                _KANLayer(prev_dim, h_dim, n_knots=n_knots, spline_order=spline_order),
            )
            layers.append(nn.LayerNorm(h_dim))
            layers.append(nn.Dropout(dropout))
            prev_dim = h_dim

        self.kan_layers = nn.Sequential(*layers)
        self.head = nn.Sequential(nn.Linear(prev_dim, 1), nn.Sigmoid())

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """``(B, F) -> (B, 1)`` probabilities."""
        x = self.kan_layers(x)
        return self.head(x)


class KANHybridModel:
    """KAN + XGBoost hybrid for binary probability prediction.

    Training procedure:
    1. Train the KAN network on ``(X, y)`` with BCE loss.
    2. Compute KAN predictions on training data.
    3. Train XGBoost on the residuals ``y - kan_preds``.

    Inference:
    ``blend * kan_proba + (1-blend) * clip(kan_proba + xgb_residual)``
    """

    def __init__(self, config: KANHybridConfig | None = None) -> None:
        _check_torch()
        self.config = config or KANHybridConfig()
        self._net: Any = None
        self._xgb: Any = None
        self._input_dim: int | None = None
        self._fitted = False

    # ------------------------------------------------------------------
    # Training
    # ------------------------------------------------------------------

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
    ) -> dict[str, list[float]]:
        """Train the hybrid model.

        Parameters
        ----------
        X : np.ndarray
            Features, shape ``(n_samples, n_features)``.
        y : np.ndarray
            Binary labels ``{0, 1}``, shape ``(n_samples,)``.

        Returns
        -------
        dict
            Training history with ``"kan_loss"`` per epoch.
        """
        _check_torch()
        self._input_dim = X.shape[1]

        # Seed everything for reproducibility
        torch.manual_seed(self.config.seed)
        np.random.seed(self.config.seed)  # noqa: NPY002

        history = self._fit_kan(X, y)
        kan_preds = self._predict_kan(X)
        self._fit_xgb_residual(X, y, kan_preds)
        self._fitted = True
        return history

    def _fit_kan(self, X: np.ndarray, y: np.ndarray) -> dict[str, list[float]]:
        """Train the KAN network with BCE loss."""
        cfg = self.config
        self._net = _KANNetwork(
            input_dim=X.shape[1],
            hidden_dims=cfg.kan_hidden_dims,
            n_knots=cfg.n_spline_knots,
            spline_order=cfg.spline_order,
            dropout=cfg.dropout,
        )

        x_t = torch.from_numpy(X.astype(np.float32))
        x_t = torch.nan_to_num(x_t, nan=0.0)
        y_t = torch.from_numpy(y.astype(np.float32)).unsqueeze(1)

        optimizer = torch.optim.Adam(self._net.parameters(), lr=cfg.learning_rate)
        loss_fn = torch.nn.BCELoss()

        history: dict[str, list[float]] = {"kan_loss": []}
        self._net.train()
        for _epoch in range(cfg.n_epochs):
            optimizer.zero_grad()
            preds = self._net(x_t)
            loss = loss_fn(preds, y_t)
            loss.backward()
            optimizer.step()
            history["kan_loss"].append(float(loss.item()))

        return history

    def _fit_xgb_residual(
        self,
        X: np.ndarray,
        y: np.ndarray,
        kan_preds: np.ndarray,
    ) -> None:
        """Train XGBoost on residuals ``y - kan_preds``."""
        import xgboost as xgb

        residuals = y.astype(np.float64) - kan_preds.astype(np.float64)

        self._xgb = xgb.XGBRegressor(
            n_estimators=self.config.xgb_n_estimators,
            max_depth=self.config.xgb_max_depth,
            learning_rate=0.1,
            random_state=self.config.seed,
        )
        self._xgb.fit(X, residuals)

    # ------------------------------------------------------------------
    # Prediction
    # ------------------------------------------------------------------

    def _predict_kan(self, X: np.ndarray) -> np.ndarray:
        """Return KAN probabilities, shape ``(n,)``."""
        self._net.eval()
        with torch.no_grad():
            x_t = torch.from_numpy(X.astype(np.float32))
            x_t = torch.nan_to_num(x_t, nan=0.0)
            probs = self._net(x_t).squeeze(-1).cpu().numpy()
        return probs  # type: ignore[no-any-return]

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """Return blended P(class=1) predictions.

        Parameters
        ----------
        X : np.ndarray
            Features, shape ``(n_samples, n_features)``.

        Returns
        -------
        np.ndarray
            Probabilities in ``[0, 1]``, shape ``(n_samples,)``.
        """
        if not self._fitted:
            raise RuntimeError(
                "KANHybridModel has not been trained. Call fit() first."
            )

        kan_preds = self._predict_kan(X)
        xgb_residual = self._xgb.predict(X)

        w = self.config.blend_weight
        blended = w * kan_preds + (1.0 - w) * np.clip(
            kan_preds + xgb_residual, 0.0, 1.0
        )
        return np.clip(blended, 0.0, 1.0)  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save model to a directory.

        Writes:
        - ``kan.pt``         -- KAN network state dict
        - ``xgb.json``       -- XGBoost residual model
        - ``config.json``    -- hybrid configuration
        """
        _check_torch()
        if not self._fitted:
            raise RuntimeError("Must call fit() before save()")

        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        torch.save(self._net.state_dict(), save_dir / "kan.pt")
        self._xgb.save_model(str(save_dir / "xgb.json"))

        meta = {
            "config": asdict(self.config),
            "input_dim": self._input_dim,
        }
        (save_dir / "config.json").write_text(json.dumps(meta, indent=2))
        logger.info("Saved KANHybridModel to %s", save_dir)

    @classmethod
    def load(cls, path: str | Path) -> KANHybridModel:
        """Load a saved model from a directory."""
        import xgboost as xgb

        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())

        cfg_dict = meta["config"]
        # Restore tuple from list
        cfg_dict["kan_hidden_dims"] = tuple(cfg_dict["kan_hidden_dims"])
        config = KANHybridConfig(**cfg_dict)

        model = cls(config)
        model._input_dim = meta["input_dim"]

        # Rebuild and load KAN network
        model._net = _KANNetwork(
            input_dim=model._input_dim,
            hidden_dims=config.kan_hidden_dims,
            n_knots=config.n_spline_knots,
            spline_order=config.spline_order,
            dropout=config.dropout,
        )
        model._net.load_state_dict(
            torch.load(load_dir / "kan.pt", weights_only=True, map_location="cpu"),
        )

        # Load XGBoost residual model
        model._xgb = xgb.XGBRegressor()
        model._xgb.load_model(str(load_dir / "xgb.json"))

        model._fitted = True
        return model
