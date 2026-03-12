"""Conditional Parameter Optimization — macro-conditioned trading parameters.

Uses XGBRegressor to predict optimal min_edge and kelly_cap from a macro
feature snapshot.  Integrates with RegimeExecutionTactics for dynamic
parameter tuning based on the current economic regime.

Usage:
    cpo = CPO()
    cpo.fit(macro_features, realized_min_edge, realized_kelly)
    pred = cpo.predict({"vix": 20.0, "dxy": 104.0})
    # pred.min_edge_cents, pred.kelly_cap, pred.confidence
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

try:
    from xgboost import XGBRegressor
except ImportError:  # pragma: no cover
    XGBRegressor = None  # type: ignore[assignment,misc]


@dataclass
class CPOConfig:
    """Configuration for conditional parameter optimization."""

    macro_features: list[str] = field(
        default_factory=lambda: [
            "vix",
            "vix_change_7d",
            "dxy",
            "yield_10y",
            "yield_2y",
            "hy_spread",
            "move_index",
        ]
    )
    target_horizon_days: int = 7
    min_edge_bounds: tuple[float, float] = (3.0, 15.0)
    kelly_cap_bounds: tuple[float, float] = (0.05, 0.40)
    default_min_edge: float = 8.0
    default_kelly_cap: float = 0.25


@dataclass(frozen=True)
class CPOPrediction:
    """Predicted optimal parameters for current macro regime."""

    min_edge_cents: float
    kelly_cap: float
    confidence: float  # 0-1, scales with valid features
    features_used: int


class CPO:
    """Conditional Parameter Optimization.

    Uses XGBRegressor to predict optimal min_edge and kelly_cap
    from a macro feature snapshot.  Unfitted model returns defaults.
    Predictions are clamped to configured bounds.
    """

    def __init__(self, config: CPOConfig | None = None) -> None:
        self.config = config or CPOConfig()
        self._edge_model: XGBRegressor | None = None
        self._kelly_model: XGBRegressor | None = None
        self._fitted = False

    def fit(
        self,
        macro_features: np.ndarray,
        realized_min_edge: np.ndarray,
        realized_kelly: np.ndarray,
    ) -> None:
        """Fit both parameter models from historical macro->outcome data."""
        if XGBRegressor is None:
            raise ImportError("xgboost required for CPO.fit()")

        self._edge_model = XGBRegressor(
            n_estimators=50,
            max_depth=3,
            learning_rate=0.1,
            random_state=42,
        )
        self._kelly_model = XGBRegressor(
            n_estimators=50,
            max_depth=3,
            learning_rate=0.1,
            random_state=42,
        )
        self._edge_model.fit(macro_features, realized_min_edge)
        self._kelly_model.fit(macro_features, realized_kelly)
        self._fitted = True

    def predict(self, macro_snapshot: dict[str, float]) -> CPOPrediction:
        """Predict optimal parameters from current macro state."""
        if not self._fitted:
            return CPOPrediction(
                min_edge_cents=self.config.default_min_edge,
                kelly_cap=self.config.default_kelly_cap,
                confidence=0.0,
                features_used=0,
            )

        row: list[float] = []
        valid = 0
        for feat in self.config.macro_features:
            val = macro_snapshot.get(feat, float("nan"))
            row.append(val)
            if not math.isnan(val):
                valid += 1

        X = np.array([row], dtype=np.float32)
        confidence = valid / max(len(self.config.macro_features), 1)

        raw_edge = float(self._edge_model.predict(X)[0])  # type: ignore[union-attr]
        raw_kelly = float(self._kelly_model.predict(X)[0])  # type: ignore[union-attr]

        lo_e, hi_e = self.config.min_edge_bounds
        lo_k, hi_k = self.config.kelly_cap_bounds
        clamped_edge = max(lo_e, min(hi_e, raw_edge))
        clamped_kelly = max(lo_k, min(hi_k, raw_kelly))

        return CPOPrediction(
            min_edge_cents=clamped_edge,
            kelly_cap=clamped_kelly,
            confidence=confidence,
            features_used=valid,
        )

    def save(self, path: str) -> None:
        """Persist fitted models to disk."""
        p = Path(path)
        p.mkdir(parents=True, exist_ok=True)
        if self._edge_model is not None:
            self._edge_model.save_model(str(p / "edge_model.json"))
        if self._kelly_model is not None:
            self._kelly_model.save_model(str(p / "kelly_model.json"))
        meta = {
            "macro_features": self.config.macro_features,
            "min_edge_bounds": list(self.config.min_edge_bounds),
            "kelly_cap_bounds": list(self.config.kelly_cap_bounds),
            "default_min_edge": self.config.default_min_edge,
            "default_kelly_cap": self.config.default_kelly_cap,
            "fitted": self._fitted,
        }
        (p / "meta.json").write_text(json.dumps(meta))

    @classmethod
    def from_model(cls, path: str) -> CPO:
        """Load a persisted CPO from disk."""
        p = Path(path)
        meta = json.loads((p / "meta.json").read_text())
        config = CPOConfig(
            macro_features=meta["macro_features"],
            min_edge_bounds=tuple(meta["min_edge_bounds"]),
            kelly_cap_bounds=tuple(meta["kelly_cap_bounds"]),
            default_min_edge=meta["default_min_edge"],
            default_kelly_cap=meta["default_kelly_cap"],
        )
        cpo = cls(config)
        if meta.get("fitted"):
            cpo._edge_model = XGBRegressor()
            cpo._edge_model.load_model(str(p / "edge_model.json"))
            cpo._kelly_model = XGBRegressor()
            cpo._kelly_model.load_model(str(p / "kelly_model.json"))
            cpo._fitted = True
        return cpo
