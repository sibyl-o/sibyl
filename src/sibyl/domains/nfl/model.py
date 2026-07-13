"""NFL prediction model — self-contained XGBoost inference.

Loads 3 XGBoost model artifacts (spread, total, win probability) and runs
inference using the NFLFeatureExtractor orchestrator. Replaces the nfl-analytics
GameOutcomeModel dependency with a standalone implementation.

Produces:
- Win probability: Direct from XGBClassifier
- Spread probability: P(home covers line) via normal CDF (math.erfc)
- Total probability: P(total > line) via normal CDF (math.erfc)

Usage:
    from sibyl.domains.nfl.model import NFLPredictionModel

    model = NFLPredictionModel(model_dir="path/to/game_outcome_v2")
    model.load()
    prob = model.predict("KXNFL-26-WIN-KC", metadata, week=5)
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any

from sibyl.domains.base import ContractMetadata, PredictionModel, _validate_feature_schema
from sibyl.domains.shared.starvation_guard import STARVED_NAN_RATIO as _STARVED_NAN_RATIO
from sibyl.domains.shared.starvation_guard import is_starved as _feat_is_starved
from sibyl.learning.calibration import BayesianCalibrationTracker

logger = logging.getLogger(__name__)


def _normal_cdf(x: float, loc: float = 0.0, scale: float = 1.0) -> float:
    """Standard normal CDF without scipy.

    Uses math.erfc: Phi(z) = 0.5 * erfc(-z / sqrt(2))
    """
    z = (x - loc) / scale
    return 0.5 * math.erfc(-z / math.sqrt(2))


def _default_model_dir() -> Path:
    """Resolve the bundled model artifacts directory."""
    return Path(__file__).parent / "models" / "game_outcome_v2"


class NFLPredictionModel(PredictionModel):
    """Self-contained XGBoost model for NFL game outcome predictions.

    Loads model artifacts from JSON files (no pickle). Uses NFLFeatureExtractor
    for feature generation and math.erfc for probability conversion (no scipy).
    """

    def __init__(self, model_dir: str = "", db: Any = None) -> None:
        self._model_dir = model_dir
        self._db = db
        self._spread_model: Any = None
        self._total_model: Any = None
        self._win_prob_model: Any = None
        self._feature_names: list[str] | None = None
        self._feature_extractor: Any = None
        self._spread_std: float = 13.5  # From metadata
        self._total_std: float = 13.1
        self._loaded: bool = False
        self._current_season: int | None = None
        self._current_week: int | None = None
        self._beta_cal: Any = None
        self._venn_abers: Any = None
        self._ensemble_win_prob: list[Any] = []
        self.calibration_tracker: BayesianCalibrationTracker | None = None
        # Phase B #22 / audit F3: predict-time drift guard. Populated by load().
        self._feature_schema: Any | None = None
        self._schema_warn_seen: set[str] = set()
        self._starvation_warned_count: int = 0
        # roadmap B2: feature-drift monitor (PSI). None until load() finds a
        # psi_reference.npz from the trainer; fail-soft (drift_scale → 1.0).
        self._psi_monitor: Any = None

    def set_week(self, season: int, week: int) -> None:
        """Set the current season/week for feature extraction."""
        self._current_season = season
        self._current_week = week

    def set_model(self, model: Any) -> None:
        """Inject a single model instance for all three targets (testing)."""
        self._spread_model = model
        self._total_model = model
        self._win_prob_model = model
        self._feature_names = []
        self._loaded = True

    def load(self) -> None:
        """Load XGBoost model artifacts from model_dir.

        Loads 3 JSON models (spread, total, win_prob), feature names,
        and metadata with uncertainty estimates.
        """
        if self._loaded:
            return

        model_path = Path(self._model_dir) if self._model_dir else _default_model_dir()

        if not model_path.exists():
            logger.info("Model directory %s not found, model not loaded", model_path)
            return

        try:
            import xgboost as xgb
        except ImportError:
            logger.warning("xgboost not installed. Install with: pip install 'sibyl[nfl]'")
            return

        try:
            # Load 3 models
            self._spread_model = xgb.XGBRegressor()
            self._spread_model.load_model(str(model_path / "spread_model.json"))

            self._total_model = xgb.XGBRegressor()
            self._total_model.load_model(str(model_path / "total_model.json"))

            self._win_prob_model = xgb.XGBClassifier()
            self._win_prob_model.load_model(str(model_path / "win_prob_model.json"))

            # Load feature names (defines feature vector order)
            with open(model_path / "feature_names.json") as f:
                self._feature_names = json.load(f)

            # Load metadata for uncertainty estimates
            meta_path = model_path / "metadata.json"
            if meta_path.exists():
                with open(meta_path) as f:
                    metadata = json.load(f)
                self._spread_std = metadata.get("spread_uncertainty", 13.5)
                self._total_std = metadata.get("total_uncertainty", 13.1)

            # Load Venn-ABERS calibrator if available
            venn_path = model_path / "venn_abers.json"
            if venn_path.exists():
                from sibyl.learning.venn_abers import VennAbersCalibrator

                self._venn_abers = VennAbersCalibrator.load(venn_path)
                logger.info("Venn-ABERS calibrator loaded")

            # Load beta calibrator if available
            beta_path = model_path / "beta_cal.json"
            if beta_path.exists():
                from sibyl.learning.beta_calibration import BetaCalibrator

                self._beta_cal = BetaCalibrator.load(beta_path)
                logger.info("Beta calibrator loaded")

            # Load ensemble win_prob models (seeds 42-46)
            self._ensemble_win_prob = []
            for seed in [42, 43, 44, 45, 46]:
                ens_path = model_path / f"win_prob_seed_{seed}.json"
                if ens_path.exists():
                    ens = xgb.XGBClassifier()
                    ens.load_model(str(ens_path))
                    self._ensemble_win_prob.append(ens)
            if len(self._ensemble_win_prob) >= 2:
                logger.info("Ensemble loaded: %d win_prob models", len(self._ensemble_win_prob))

            # NFL v5 (panel-ruled): the 60/40 Bayesian blend is REMOVED from
            # the inference path — the 3-feature overlay was blended AFTER
            # beta calibration, destroying the calibration guarantee, and
            # never actually loaded in production (v4 ships no bayesian/
            # artifact, so this is a live no-op). The rebuilt 15-20-feature
            # partial-pooling overlay (v6) must re-enter via post-blend
            # calibration, not this path. NFLBayesianExpert remains available
            # for offline validation tooling.

            # Validate feature schema against loaded model
            _validate_feature_schema(self._win_prob_model, self._feature_names, "NFL win_prob")

            # Load per-model feature_schema.json (predict-time drift guard).
            try:
                from sibyl.models.feature_schema import read_feature_schema

                self._feature_schema = read_feature_schema(model_path)
            except Exception:  # noqa: BLE001
                logger.debug("read_feature_schema failed for %s", model_path, exc_info=True)
                self._feature_schema = None

            # roadmap B2: load the drift reference if the trainer wrote one.
            from sibyl.monitoring.psi_monitor import load_psi_monitor

            self._psi_monitor = load_psi_monitor(model_path)

            self._loaded = True
            logger.info(
                "Loaded NFL models from %s (%d features, spread_std=%.1f, total_std=%.1f)",
                model_path,
                len(self._feature_names),
                self._spread_std,
                self._total_std,
            )

        except Exception:
            logger.exception("Failed to load NFL models from %s", model_path)

    def unload(self) -> None:
        """Release model resources."""
        self._spread_model = None
        self._total_model = None
        self._win_prob_model = None
        self._feature_names = None
        self._feature_extractor = None
        self._beta_cal = None
        self._venn_abers = None
        self._ensemble_win_prob = []
        self._loaded = False

    def predict_full(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> dict[str, Any]:
        """Produce full prediction including spread, total, win_prob, and uncertainty."""
        if not self._loaded:
            return {"probability": 0.5, "confidence": 0.0}

        home_team = metadata.extra.get("home_team", "")
        away_team = metadata.extra.get("away_team", "")
        season = metadata.extra.get("season", self._current_season or 2026)
        week = context.get("week", self._current_week)

        # For non-WIN contracts, away_team is required for meaningful prediction.
        # WIN contracts (e.g., season win totals) may legitimately lack an away_team;
        # XGBoost handles NaN features gracefully, so let prediction proceed.
        if not away_team and metadata.contract_type != "win":
            return {"probability": 0.5, "confidence": 0.0}

        try:
            import numpy as np

            # Extract features via orchestrator
            features = self._get_features(home_team, away_team, season, week)

            # Phase B #22 / audit F3: predict-time feature_schema drift guard.
            # Soft-fail (warn, continue) — schema validation is observability.
            if self._feature_schema is not None and features:
                from sibyl.models.feature_schema import FeatureSchemaError

                try:
                    self._feature_schema.validate(features, allow_unknown=True)
                except FeatureSchemaError as exc:
                    fingerprint = str(exc)
                    if fingerprint not in self._schema_warn_seen:
                        self._schema_warn_seen.add(fingerprint)
                        logger.warning(
                            "feature_schema drift in NFL model %s: %s",
                            self._model_dir or "<default>",
                            exc,
                        )

            # Build feature vector in training order
            feature_cols = self._feature_names or []
            X = np.array(
                [[features.get(col, float("nan")) for col in feature_cols]],
                dtype=np.float32,
            )

            # Starvation guard (2026-07-13): a mostly-NaN vector makes XGBoost
            # emit a ~0.5 prob while confidence (below) is a static ~0.55 —
            # a fake-confident neutral that trades real capital and evades the
            # conf~0 tripwire (the MLB $75-bleed class). Return the honest
            # conf=0 stub so the conf<=0 guard fires. See starvation_guard.py.
            _starved, _nan_ratio = _feat_is_starved(X)
            if _starved:
                if self._starvation_warned_count == 0:
                    logger.warning(
                        "NFL model %s: feature vector %.0f%% NaN (> %.0f%% "
                        "starvation floor) — honest conf=0 stub, no trade.",
                        self._model_dir,
                        _nan_ratio * 100,
                        _STARVED_NAN_RATIO * 100,
                    )
                else:
                    logger.debug(
                        "NFL model starved: %.0f%% NaN (>%.0f%%)",
                        _nan_ratio * 100,
                        _STARVED_NAN_RATIO * 100,
                    )
                self._starvation_warned_count += 1
                return {"probability": 0.5, "confidence": 0.0}

            # Run inference
            home_spread = float(self._spread_model.predict(X)[0])
            total_points = float(self._total_model.predict(X)[0])

            # Ensemble win_prob prediction
            ensemble_std = None
            if len(self._ensemble_win_prob) >= 2:
                ens_probs = [float(m.predict_proba(X)[0, 1]) for m in self._ensemble_win_prob]
                raw_win_prob = float(np.mean(ens_probs))
                ensemble_std = float(np.std(ens_probs))
            else:
                raw_win_prob = float(self._win_prob_model.predict_proba(X)[0, 1])
            home_win_prob = raw_win_prob

            # Beta calibration is the final STATIC transform on the win
            # probability (v5, panel-ruled): with the 60/40 Bayesian blend
            # removed, nothing uncalibrated mixes in behind the calibrator.
            # The BayesianCalibrationTracker below is a separate ADAPTIVE
            # live-drift layer — it adjusts the CONTRACT probability and is
            # fit on live contract-settlement feedback (its own domain), a
            # recalibration cascade rather than the blend's domain mixing.
            if self._beta_cal is not None:
                home_win_prob = self._beta_cal.transform(home_win_prob)

            # Convert to contract probability
            prob = self._contract_probability(
                metadata.contract_type,
                metadata,
                home_win_prob,
                home_spread,
                total_points,
            )

            if self.calibration_tracker is not None:
                prob = self.calibration_tracker.adjusted_prob(prob)

            # Conformal interval from Venn-ABERS — WIN contracts only, and
            # from the RAW pre-calibration score (v5, panel-ruled): VA is
            # fit on raw val-split ensemble scores, so (a) feeding it the
            # beta-calibrated (or tracker-adjusted) prob is a domain shift,
            # and (b) spread/total contract probs are CDF-transformed
            # quantities VA never saw — those honestly get NO interval until
            # per-market calibrators ship (v6).
            prob_lower = None
            prob_upper = None
            if self._venn_abers is not None and metadata.contract_type == "win":
                try:
                    prob_lower, prob_upper = self._venn_abers.predict_interval(raw_win_prob)
                except Exception:
                    logger.debug("Venn-ABERS interval failed", exc_info=True)

            confidence = max(0.1, 1.0 - (self._spread_std / 20.0))

            # roadmap B2: drift_scale (>= 1.0) de-levers Kelly under feature
            # drift via directional.py; 1.0 (no monitor / no drift) = exact no-op.
            from sibyl.monitoring.drift_scale import drift_scale_for

            result = {
                "probability": prob,
                "confidence": confidence,
                "prob_lower": prob_lower,
                "prob_upper": prob_upper,
                "drift_scale": drift_scale_for(self._psi_monitor, features),
                "home_spread": round(home_spread, 1),
                "total_points": round(total_points, 1),
                "home_win_probability": round(home_win_prob, 3),
                "spread_std": round(self._spread_std, 2),
                "total_std": round(self._total_std, 2),
            }
            if ensemble_std is not None:
                result["ensemble_std"] = round(ensemble_std, 6)
                result["ensemble_uncertainty"] = round(ensemble_std, 6)
            return result

        except Exception:
            logger.exception("predict_full failed for %s", contract_id)
            return {"probability": 0.5, "confidence": 0.0}

    def _get_features(
        self, home_team: str, away_team: str, season: int, week: int | None
    ) -> dict[str, float]:
        """Get features from the orchestrator, creating it lazily."""
        if self._feature_extractor is None:
            from sibyl.domains.nfl.features.extractor import NFLFeatureExtractor

            self._feature_extractor = NFLFeatureExtractor(self._db)
        result = self._feature_extractor.extract(home_team, away_team, season, week or 1)
        return dict(result)

    def _contract_probability(
        self,
        contract_type: str,
        metadata: ContractMetadata,
        home_win_prob: float,
        home_spread: float,
        total_points: float,
    ) -> float:
        """Convert model outputs to probability for a specific contract type."""
        if contract_type == "win":
            return home_win_prob

        # Defensive NaN guard. max(0.01, min(0.99, NaN)) returns 0.99 in
        # CPython, which masquerades as a high-confidence prediction.
        def _clamp(p: float) -> float:
            if math.isnan(p):
                p = 0.5
            return max(0.01, min(0.99, p))

        if contract_type == "spread":
            line = metadata.extra.get("line")
            if line is None:
                return 0.5
            # P(home_spread + line > 0) — positive line means home is underdog
            prob = _normal_cdf(home_spread + line, loc=0, scale=self._spread_std)
            return _clamp(prob)

        if contract_type == "total":
            line = metadata.extra.get("line")
            if line is None:
                return 0.5
            # P(total > line) = 1 - Phi((line - total_points) / std)
            prob = 1.0 - _normal_cdf(line, loc=total_points, scale=self._total_std)
            return _clamp(prob)

        return 0.5
