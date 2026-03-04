"""Equities prediction model -- XGBoost inference for stock outperformance.

Predicts P(stock outperforms median over next 30 days) from ~90 features.
Binary classification using trained XGBoost model.

Falls back to 0.5 / 0.0 (no-edge) when model not loaded.
Uses math.erfc for normal CDF (no scipy dependency).

Usage:
    from sibyl.domains.equities.model import EquitiesPredictionModel

    model = EquitiesPredictionModel(model_dir="models/equities_v1")
    model.load()
    prob = model.predict("AAPL", metadata, prices=prices_df,
                         fundamentals=fundamentals_df)
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.domains.equities.bayesian_expert import EquitiesBayesianExpert
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

import numpy as np

from sibyl.domains.base import ContractMetadata, PredictionModel
from sibyl.learning.calibration import BayesianCalibrationTracker

logger = logging.getLogger(__name__)


def _normal_cdf(x: float, loc: float = 0.0, scale: float = 1.0) -> float:
    """Standard normal CDF without scipy.

    Uses math.erfc: Phi(z) = 0.5 * erfc(-z / sqrt(2))
    """
    z = (x - loc) / scale
    return 0.5 * math.erfc(-z / math.sqrt(2))


class EquitiesPredictionModel(PredictionModel):
    """XGBoost model for stock outperformance prediction.

    Loads a single XGBClassifier from JSON artifacts and predicts
    P(stock outperforms median return over next 30 days).

    When the caller provides price, fundamental, LLM analysis, and
    insider data via the ``**context`` dict, the model extracts ~90
    features via ``EquitiesFeatureExtractor`` and runs full XGBoost
    inference.  Without data it falls back to 0.5 / 0.0 (no-edge).
    """

    def __init__(self, model_dir: str = "") -> None:
        self._model_dir = model_dir
        self._classifier: Any = None
        self._feature_names: list[str] | None = None
        self._loaded: bool = False
        self._beta_cal: Any = None
        self._venn_abers: Any = None
        self._bayesian_expert: EquitiesBayesianExpert | None = None
        self._stacker: DirichletStacker | None = None
        self._feature_extractor: EquitiesFeatureExtractor | None = None
        self._metadata: dict[str, Any] = {}
        self.calibration_tracker: BayesianCalibrationTracker | None = None

    def load(self) -> None:
        """Load XGBoost model artifacts from model_dir.

        Loads model.json, feature_names.json, and optional calibrators.
        No-op if model_dir is missing or does not exist.
        """
        if self._loaded:
            return

        if not self._model_dir:
            logger.debug("No model_dir configured for equities model -- not loaded")
            return

        model_path = Path(self._model_dir)
        if not model_path.exists():
            logger.info(
                "Equities model directory %s not found, model not loaded",
                model_path,
            )
            return

        try:
            import xgboost as xgb
        except ImportError:
            logger.warning("xgboost not installed. Install with: pip install xgboost")
            return

        try:
            self._classifier = xgb.XGBClassifier()
            self._classifier.load_model(str(model_path / "model.json"))

            with open(model_path / "feature_names.json") as f:
                self._feature_names = json.load(f)

            # Load training metadata if available
            meta_path = model_path / "metadata.json"
            if meta_path.exists():
                with open(meta_path) as f:
                    self._metadata = json.load(f)

            # Load Venn-ABERS calibrator if available
            venn_path = model_path / "venn_abers.json"
            if venn_path.exists():
                from sibyl.learning.venn_abers import VennAbersCalibrator

                self._venn_abers = VennAbersCalibrator.load(venn_path)
                logger.info("Venn-ABERS calibrator loaded from %s", venn_path)
            else:
                self._venn_abers = None

            # Load beta calibrator if available
            beta_path = model_path / "beta_cal.json"
            if beta_path.exists():
                from sibyl.learning.beta_calibration import BetaCalibrator

                self._beta_cal = BetaCalibrator.load(beta_path)
                logger.info("Beta calibrator loaded from %s", beta_path)

            # Load Bayesian calibration tracker state if available
            cal_path = model_path / "calibration.json"
            if cal_path.exists():
                with open(cal_path) as f:
                    cal_state = json.load(f)
                self.calibration_tracker = BayesianCalibrationTracker()
                self.calibration_tracker.buckets = {
                    int(k): v for k, v in cal_state.get("buckets", {}).items()
                }
                self.calibration_tracker.n_updates = cal_state.get("n_updates", 0)
                logger.info("Calibration tracker loaded from %s", cal_path)

            # Load Bayesian expert (sector regime model) if available
            bayesian_path = model_path / "bayesian"
            if bayesian_path.exists() and (bayesian_path / "posterior.json").exists():
                try:
                    from sibyl.domains.equities.bayesian_expert import (
                        EquitiesBayesianExpert,
                    )

                    self._bayesian_expert = EquitiesBayesianExpert.load(
                        bayesian_path,
                    )
                    logger.info(
                        "Bayesian expert loaded from %s", bayesian_path,
                    )
                except Exception:
                    logger.warning(
                        "Failed to load Bayesian expert from %s",
                        bayesian_path,
                        exc_info=True,
                    )

            # Load DirichletStacker if available
            stacker_path = model_path / "stacker.json"
            if stacker_path.exists():
                try:
                    from sibyl.learning.dirichlet_stacker import DirichletStacker

                    self._stacker = DirichletStacker.load(stacker_path)
                    logger.info("DirichletStacker loaded from %s", stacker_path)
                except Exception:
                    logger.warning(
                        "Failed to load DirichletStacker from %s",
                        stacker_path,
                        exc_info=True,
                    )

            self._loaded = True
            logger.info(
                "Loaded equities model from %s (%d features)",
                model_path,
                len(self._feature_names or []),
            )

        except Exception:
            logger.exception("Failed to load equities model from %s", model_path)

    def unload(self) -> None:
        """Release model resources."""
        self._classifier = None
        self._feature_names = None
        self._beta_cal = None
        self._venn_abers = None
        self._bayesian_expert = None
        self._stacker = None
        self._feature_extractor = None
        self._metadata = {}
        self._loaded = False

    def predict(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> float:
        """Predict probability of stock outperformance.

        Args:
            contract_id: Ticker symbol (e.g. "AAPL").
            metadata: Parsed metadata with domain="equities".
            **context: Data for feature extraction. Expected keys:
                prices: pd.DataFrame -- OHLCV price history
                fundamentals: pd.DataFrame -- fundamental ratios
                llm_analysis: dict -- LLM analysis signals
                insider_signals: dict -- insider transaction summary
                macro: dict -- macro/market regime features
                earnings: pd.DataFrame -- earnings history

        Returns:
            Probability (0.0-1.0) that the stock outperforms median
            over the next 30 days. Returns 0.5 when model not loaded.
        """
        result = self.predict_full(contract_id, metadata, **context)
        return float(result.get("probability", 0.5))

    def predict_full(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> dict[str, Any]:
        """Full prediction with probability, confidence, and diagnostics.

        Returns:
            Dict with keys:
            - probability: float (calibrated)
            - confidence: float (0-1, based on feature completeness)
            - raw_probability: float (pre-calibration)
            - features_present: int
            - features_total: int
            - feature_importance_top5: list of (name, importance) tuples
            - prob_lower: float | None (Venn-ABERS lower bound)
            - prob_upper: float | None (Venn-ABERS upper bound)
        """
        if not self._loaded:
            return {"probability": 0.5, "confidence": 0.0}

        ticker = contract_id.upper().strip()

        # Extract features from context data
        extracted = False
        features: dict[str, float | None] = {}
        try:
            features = self._extract_features(ticker, context)
            if features:
                extracted = True
        except Exception:
            logger.warning(
                "Equities feature extraction failed for %s, falling back to stub",
                ticker,
                exc_info=True,
            )

        if not extracted:
            return {"probability": 0.5, "confidence": 0.0}

        # Build feature vector in correct order
        feature_cols = self._feature_names or []
        X = np.array(
            [[features.get(col, float("nan")) for col in feature_cols]],
            dtype=np.float32,
        )

        # Count present (non-NaN) features
        features_present = int(np.sum(~np.isnan(X[0])))
        features_total = len(feature_cols)

        # Run inference
        raw_prob = float(self._classifier.predict_proba(X)[0, 1])

        # Apply beta calibration if available
        prob = raw_prob
        if self._beta_cal is not None:
            prob = self._beta_cal.transform(prob)

        # Apply Bayesian calibration tracker if available
        if self.calibration_tracker is not None:
            prob = self.calibration_tracker.adjusted_prob(prob)

        # Expert probabilities for stacking
        expert_probs: dict[str, float] = {"ml": prob}

        # Blend with Bayesian expert (regime model) if available
        if self._bayesian_expert is not None and self._bayesian_expert.is_fitted:
            macro_features = context.get("macro_bayesian") or {}
            bayesian_feature_names = self._bayesian_expert.feature_names
            try:
                bayesian_prob = self._bayesian_expert.predict_single(
                    macro_features, bayesian_feature_names,
                )
                expert_probs["bayesian"] = bayesian_prob
                
                if hasattr(self, "_stacker") and self._stacker is not None:
                    prob = self._stacker.combine(expert_probs, ticker)
                else:
                    # Fallback to 50/50 if no stacker loaded
                    prob = 0.5 * prob + 0.5 * bayesian_prob
            except Exception:
                logger.debug(
                    "Bayesian expert prediction failed, using XGBoost only",
                    exc_info=True,
                )

        # Clamp to avoid extremes
        prob = max(0.01, min(0.99, prob))

        # Conformal prediction interval from Venn-ABERS
        prob_lower = None
        prob_upper = None
        if self._venn_abers is not None:
            try:
                prob_lower, prob_upper = self._venn_abers.predict_interval(prob)
            except Exception:
                logger.debug("Venn-ABERS interval failed", exc_info=True)

        # Top-5 feature importances
        top5: list[tuple[str, float]] = []
        if hasattr(self._classifier, "feature_importances_"):
            importances = self._classifier.feature_importances_
            indexed = sorted(
                zip(feature_cols, importances),
                key=lambda x: x[1],
                reverse=True,
            )
            top5 = [(name, round(float(imp), 6)) for name, imp in indexed[:5]]

        # Confidence: based on fraction of features present
        feature_frac = features_present / features_total if features_total > 0 else 0.0
        confidence = max(0.1, min(1.0, feature_frac))

        return {
            "probability": prob,
            "confidence": confidence,
            "raw_probability": raw_prob,
            "expert_probs": expert_probs,
            "features_present": features_present,
            "features_total": features_total,
            "feature_importance_top5": top5,
            "prob_lower": prob_lower,
            "prob_upper": prob_upper,
        }

    def _extract_features(
        self, ticker: str, context: dict[str, Any]
    ) -> dict[str, float | None]:
        """Extract features using the equities feature extractor.

        Creates the extractor lazily on first call. DataFrames are pulled
        from the caller's context dict -- the model never fetches data.
        """
        if self._feature_extractor is None:
            from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

            self._feature_extractor = EquitiesFeatureExtractor()

        raw = self._feature_extractor.extract(
            prices=context.get("prices"),
            fundamentals=context.get("fundamentals"),
            llm_analysis=context.get("llm_analysis"),
            insider_signals=context.get("insider_signals"),
            macro=context.get("macro"),
            as_of=context.get("as_of"),
            news_signals=context.get("news_signals"),
            institutional_signals=context.get("institutional_signals"),
            short_interest_signals=context.get("short_interest_signals"),
            estimates_data=context.get("estimates_data"),
            options_flow=context.get("options_flow"),
            congressional_signals=context.get("congressional_signals"),
            price_target_data=context.get("price_target_data"),
            cross_domain_signals=context.get("cross_domain_signals"),
            financial_scores=context.get("financial_scores"),
            fmp_technical=context.get("fmp_technical"),
        )
        result: dict[str, float | None] = {k: v for k, v in raw.items()}
        return result

    @property
    def is_loaded(self) -> bool:
        """Whether model artifacts are loaded."""
        return self._loaded

    @property
    def model_metadata(self) -> dict[str, Any]:
        """Training metadata (accuracy, AUC, date, etc.)."""
        return dict(self._metadata)
