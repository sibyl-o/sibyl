"""Equities prediction model -- XGBoost inference for stock outperformance.

Predicts P(stock outperforms median over next 126 days) from ~90 features.
Binary classification using trained XGBoost model.

Falls back to 0.5 / 0.0 (no-edge) when model not loaded.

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
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.domains.equities.bayesian_expert import EquitiesBayesianExpert
    from sibyl.domains.equities.dl_stacker import EquitiesDLStacker
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor
    from sibyl.learning.dirichlet_stacker import DirichletStacker

import numpy as np

from sibyl.domains.base import ContractMetadata, PredictionModel, _validate_feature_schema
from sibyl.learning.calibration import BayesianCalibrationTracker

logger = logging.getLogger(__name__)

# M3: Minimum number of non-NaN features required for inference.
# Below this threshold the model returns the no-edge fallback (0.5).
_MIN_FEATURES_FOR_INFERENCE = 5


class EquitiesPredictionModel(PredictionModel):
    """XGBoost model for stock outperformance prediction.

    Loads a single XGBClassifier from JSON artifacts and predicts
    P(stock outperforms median return over next 126 days).

    When the caller provides price, fundamental, LLM analysis, and
    insider data via the ``**context`` dict, the model extracts ~90
    features via ``EquitiesFeatureExtractor`` and runs full XGBoost
    inference.  Without data it falls back to 0.5 / 0.0 (no-edge).
    """

    # H11 FIX: Make ensemble blend weight configurable via model metadata
    # or constructor. Default 0.6 (60% primary, 40% ensemble) is a reasonable
    # prior but can be overridden per model version.
    DEFAULT_ENSEMBLE_WEIGHT: float = 0.6

    def __init__(
        self,
        model_dir: str = "",
        ensemble_weight: float | None = None,
        *,
        use_dl_stacker: bool = True,
    ) -> None:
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
        self._horizon_ensemble: Any = None  # HorizonEnsemble if loaded
        self._ensemble_weight: float = (
            ensemble_weight if ensemble_weight is not None else self.DEFAULT_ENSEMBLE_WEIGHT
        )
        # Phase 2: Deep learning experts (legacy skeleton — pre-Slice-3)
        self._tft_expert: Any = None
        self._autoencoder_expert: Any = None
        self._factor_timing_expert: Any = None
        # Slice 3: DL stacker over 5 sibling-dir DL experts (v8h overlay).
        # Default ON — fail-closed: if the overlay artifacts
        # (``<model_dir>/dl_stacker.json`` and ``<model_dir>/<expert>/``)
        # don't exist, the load is a silent no-op and the v7 baseline path
        # runs unchanged.
        self._use_dl_stacker: bool = bool(use_dl_stacker)
        self._dl_experts: dict[str, Any] = {}
        self._dl_stacker: EquitiesDLStacker | None = None
        # Phase B #22 / audit F3: predict-time drift guard. Populated by
        # ``load()`` via ``read_feature_schema(model_dir)`` — None for legacy
        # model directories that pre-date the per-trainer schema wiring.
        self._feature_schema: Any | None = None
        # roadmap B2: feature-drift monitor (PSI). None until load() finds a
        # psi_reference.npz from the trainer; fail-soft (drift_scale → 1.0).
        self._psi_monitor: Any = None
        # Don't re-warn on identical drift on every predict call — surface
        # the schema mismatch once per (model_dir, frozenset(diff)) instance.
        self._schema_warn_seen: set[str] = set()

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
            # Load metadata first to determine model type
            meta_path = model_path / "metadata.json"
            if meta_path.exists():
                with open(meta_path) as f:
                    self._metadata = json.load(f)

            # Determine model framework from metadata
            mode = self._metadata.get("mode", "binary") if self._metadata else "binary"
            model_type = (
                self._metadata.get("model_type", "xgboost") if self._metadata else "xgboost"
            )

            if model_type == "lambdarank":
                # LightGBM LambdaRank model
                import lightgbm as lgb

                self._classifier = lgb.Booster(model_file=str(model_path / "model.json"))
                logger.info("Loaded LightGBM LambdaRank model from %s", model_path)
            else:
                # XGBoost model
                if mode == "cross_sectional":
                    self._classifier = xgb.XGBRegressor()
                else:
                    self._classifier = xgb.XGBClassifier()
                self._classifier.load_model(str(model_path / "model.json"))

            with open(model_path / "feature_names.json") as f:
                self._feature_names = json.load(f)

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

            # Load Bayesian expert (macro-regime model) if available.
            # Production v6/v7/v8c don't ship a co-located bayesian/ subdir;
            # the artifact lives in a sibling models/equities_bayesian_v* dir
            # (separate train cycle from XGBoost). Schema match is already
            # exact — equities/plugin.py:_load_macro_features produces the
            # same 12 names (vix, yield_*, credit_*, sector_*, *_momentum)
            # that the artifact's feature_names expects, so no adapter is
            # needed here (unlike NHL/MLB).
            from sibyl.learning.bayesian_expert import find_bayesian_artifact

            bayesian_path = find_bayesian_artifact(
                model_path, sibling_dirs=("equities_bayesian_v1",)
            )
            if bayesian_path is not None:
                try:
                    from sibyl.domains.equities.bayesian_expert import (
                        EquitiesBayesianExpert,
                    )

                    self._bayesian_expert = EquitiesBayesianExpert.load(
                        bayesian_path,
                    )
                    logger.info(
                        "Bayesian expert loaded from %s",
                        bayesian_path,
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

            # Load multi-horizon ensemble if sub-model dirs exist
            # Looks for sibling dirs named <model_dir>_5d, <model_dir>_63d etc.
            self._load_horizon_ensemble(model_path)

            # Phase 2: Load deep learning experts (optional, fail silently)
            self._load_dl_experts(model_path)

            # Slice 3: load 5-expert DL stacker bundle (v8h overlay).
            # Opt-out via use_dl_stacker=False; fail-closed when artifacts absent.
            if self._use_dl_stacker:
                self._load_dl_overlay_experts(model_path)
                self._load_dl_overlay_stacker(model_path)

            # Validate feature schema against loaded model
            if self._feature_names:
                _validate_feature_schema(self._classifier, self._feature_names, "Equities")

            # Load per-model feature_schema.json (predict-time drift guard).
            # Best-effort: missing file → ``None`` (legacy models pre-PR #150
            # ship without it); the predict-time validator no-ops in that case.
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
                "Loaded equities model from %s (%d features%s)",
                model_path,
                len(self._feature_names or []),
                f", ensemble={len(self._horizon_ensemble.horizons)}h"
                if self._horizon_ensemble and self._horizon_ensemble.is_loaded
                else "",
            )

        except Exception:
            logger.exception("Failed to load equities model from %s", model_path)

    def _load_dl_experts(self, model_path: Path) -> None:
        """Load optional deep learning experts (Phase 2 alpha recovery)."""
        model_dir = model_path.parent

        # TFT expert
        tft_dir = model_dir / "tft"
        if (tft_dir / "config.json").exists():
            try:
                from sibyl.domains.equities.temporal_fusion import EquitiesTFTModel

                self._tft_expert = EquitiesTFTModel.load(str(tft_dir))
                logger.info("TFT expert loaded from %s", tft_dir)
            except Exception:
                logger.debug("TFT expert load failed", exc_info=True)

        # Conditional autoencoder
        ae_dir = model_dir / "autoencoder"
        if (ae_dir / "config.json").exists():
            try:
                from sibyl.domains.equities.conditional_autoencoder import (
                    ConditionalAutoencoder,
                )

                self._autoencoder_expert = ConditionalAutoencoder.load(str(ae_dir))
                logger.info("Autoencoder expert loaded from %s", ae_dir)
            except Exception:
                logger.debug("Autoencoder expert load failed", exc_info=True)

        # Factor timing (stateless — just config)
        ft_dir = model_dir / "factor_timing"
        if (ft_dir / "config.json").exists():
            try:
                import json as _json

                from sibyl.domains.equities.factor_timing import (
                    FactorTimingConfig,
                    FactorTimingModel,
                )

                ft_cfg = _json.loads((ft_dir / "config.json").read_text())
                self._factor_timing_expert = FactorTimingModel(config=FactorTimingConfig(**ft_cfg))
                logger.info("Factor timing expert loaded from %s", ft_dir)
            except Exception:
                logger.debug("Factor timing expert load failed", exc_info=True)

    # Registry of expert ids for the v8h DL overlay.
    _DL_OVERLAY_EXPERT_IDS: tuple[str, ...] = (
        "tft",
        "patch_tst",
        "mamba",
        "kan",
        "chronos_lite",
    )

    def _load_dl_overlay_experts(self, model_path: Path) -> None:
        """Load 5 v8h-style DL experts from per-version sibling directories.

        Convention: ``<model_dir>/<expert_id>/`` holds ``config.json`` +
        ``model.pt`` for each expert. Missing experts are skipped silently
        — partial bundles are valid (e.g., during incremental re-training).
        Per-expert load failures are caught individually so a single broken
        checkpoint doesn't block the rest.
        """
        from sibyl.domains.equities.dl_experts._shared import load_expert_checkpoint
        from sibyl.domains.equities.dl_experts.chronos_lite_trainer import (
            ChronosLiteEquitiesModel,
        )
        from sibyl.domains.equities.dl_experts.kan_trainer import KANEquitiesModel
        from sibyl.domains.equities.dl_experts.mamba_trainer import MambaEquitiesModel
        from sibyl.domains.equities.dl_experts.patch_tst_trainer import PatchTSTEquitiesModel
        from sibyl.domains.equities.dl_experts.tft_trainer import TFTEquitiesModel

        registry: dict[str, type] = {
            "tft": TFTEquitiesModel,
            "patch_tst": PatchTSTEquitiesModel,
            "mamba": MambaEquitiesModel,
            "kan": KANEquitiesModel,
            "chronos_lite": ChronosLiteEquitiesModel,
        }
        for expert_id in self._DL_OVERLAY_EXPERT_IDS:
            expert_dir = model_path / expert_id
            if not (expert_dir / "config.json").exists():
                continue
            try:
                state_dict, config = load_expert_checkpoint(expert_dir)
                model_cls: Any = registry[expert_id]
                self._dl_experts[expert_id] = model_cls.from_checkpoint(state_dict, config)
                logger.info("v8h DL expert %s loaded from %s", expert_id, expert_dir)
            except Exception:
                logger.warning(
                    "Failed to load v8h DL expert %s from %s",
                    expert_id,
                    expert_dir,
                    exc_info=True,
                )

    def _load_dl_overlay_stacker(self, model_path: Path) -> None:
        """Load the EquitiesDLStacker JSON bundle if present."""
        stacker_path = model_path / "dl_stacker.json"
        if not stacker_path.exists():
            return
        try:
            from sibyl.domains.equities.dl_stacker import EquitiesDLStacker

            self._dl_stacker = EquitiesDLStacker.load(stacker_path)
            logger.info(
                "EquitiesDLStacker loaded from %s (%d experts, fitted=%s)",
                stacker_path,
                len(self._dl_stacker.expert_names),
                self._dl_stacker.fitted,
            )
        except Exception:
            logger.warning(
                "Failed to load EquitiesDLStacker from %s",
                stacker_path,
                exc_info=True,
            )

    def _load_horizon_ensemble(self, model_path: Path) -> None:
        """Try to load multi-horizon ensemble from sibling directories."""
        try:
            from sibyl.domains.equities.horizon_ensemble import HorizonEnsemble

            # Convention: sibling dirs named <base>_5d, <base>_21d, <base>_63d
            # e.g. models/equities_v7_5d alongside models/equities_v7a_short
            parent = model_path.parent
            base = model_path.name

            # Also check for explicit ensemble_horizons in metadata
            horizon_dirs: dict[int, str] = {}
            ensemble_cfg = self._metadata.get("ensemble_horizons", {})

            if ensemble_cfg:
                # Explicit config from metadata
                for h_str, h_dir in ensemble_cfg.items():
                    h_path = Path(h_dir)
                    if h_path.exists():
                        horizon_dirs[int(h_str)] = str(h_path)
            else:
                # Auto-discover sibling dirs matching pattern. 30/60/90/120
                # added 2026-05-21 for horizon-stratified paper books (G2).
                for horizon in (5, 10, 21, 30, 42, 60, 63, 90, 120, 126, 252):
                    candidates = [
                        parent / f"{base}_{horizon}d",
                        parent / f"{base.rsplit('_', 1)[0]}_{horizon}d",
                    ]
                    for cand in candidates:
                        if cand.exists() and (cand / "model.json").exists():
                            horizon_dirs[horizon] = str(cand)
                            break

                # Include self as the primary horizon
                primary_h = self._metadata.get("target_horizon_days", 21)
                if horizon_dirs and primary_h not in horizon_dirs:
                    horizon_dirs[primary_h] = str(model_path)

            if len(horizon_dirs) >= 2:
                self._horizon_ensemble = HorizonEnsemble.from_dirs(horizon_dirs)
                if self._horizon_ensemble.is_loaded:
                    logger.info(
                        "Horizon ensemble loaded: %s",
                        sorted(self._horizon_ensemble.horizons),
                    )
        except ImportError:
            pass
        except Exception:
            logger.debug("Horizon ensemble loading failed", exc_info=True)

    def unload(self) -> None:
        """Release model resources."""
        self._classifier = None
        self._feature_names = None
        self._beta_cal = None
        self._venn_abers = None
        self._bayesian_expert = None
        self._stacker = None
        self._horizon_ensemble = None
        self._feature_extractor = None
        self._metadata = {}
        self._dl_experts = {}
        self._dl_stacker = None
        self._loaded = False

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

        # Phase B #22 / audit F3: predict-time feature_schema drift guard.
        # Soft-fail (warn, continue) — schema validation is observability,
        # not a fill-blocker; PredictionQualityGate is the hard chokepoint.
        # De-duped per (mismatch-fingerprint) so a persistent drift logs once.
        if self._feature_schema is not None:
            from sibyl.models.feature_schema import FeatureSchemaError

            try:
                self._feature_schema.validate(features, allow_unknown=True)
            except FeatureSchemaError as exc:
                fingerprint = str(exc)
                if fingerprint not in self._schema_warn_seen:
                    self._schema_warn_seen.add(fingerprint)
                    logger.warning(
                        "feature_schema drift in equities model %s: %s",
                        self._model_dir,
                        exc,
                    )

        # Build feature vector in correct order
        feature_cols = self._feature_names or []
        X = np.array(
            [[features.get(col, float("nan")) for col in feature_cols]],
            dtype=np.float32,
        )

        # Count present (non-NaN) features
        features_present = int(np.sum(~np.isnan(X[0])))
        features_total = len(feature_cols)

        # M3: Require minimum number of features for meaningful inference
        if features_present < _MIN_FEATURES_FOR_INFERENCE:
            logger.info(
                "Only %d/%d features present for %s (min %d), returning no-edge",
                features_present,
                features_total,
                ticker,
                _MIN_FEATURES_FOR_INFERENCE,
            )
            return {"probability": 0.5, "confidence": 0.0}

        # Run inference — handle both classifier (predict_proba) and regressor (predict)
        is_regressor = not hasattr(self._classifier, "predict_proba")
        if not is_regressor:
            raw_prob = float(self._classifier.predict_proba(X)[0, 1])
        else:
            # LightGBM Booster or XGBRegressor: pass DataFrame with column names
            # to ensure feature order matches training (prevents silent mismatch)
            import pandas as pd

            X_df = pd.DataFrame(X, columns=feature_cols)
            raw_score = float(self._classifier.predict(X_df)[0])
            # Detect LambdaRank — its scores are unbounded rank values. Clipping
            # to [0.01, 0.99] collapses rank distribution and destroys cross-
            # sectional discrimination. Pass raw score through; downstream
            # consumers (ValuePortfolioBuilder) rank, they don't interpret as
            # probability. For XGBRegressor which outputs something probability-
            # like, keep the clip as a safety net.
            is_lambdarank = (
                "lgb" in type(self._classifier).__module__.lower()
                or "lightgbm" in type(self._classifier).__module__.lower()
            )
            if is_lambdarank:
                raw_prob = raw_score  # unclipped rank score
            else:
                raw_prob = float(np.clip(raw_score, 0.01, 0.99))

        # Apply calibration.
        # For regressors (LambdaRank), BetaCalibrator is skipped — scores are
        # rank-based, not probabilistic — so the raw score passes through
        # unchanged. (D7: a dead isotonic-calibration branch that was never
        # fit/loaded was removed here; this is its byte-identical behavior.)
        prob = raw_prob
        if not is_regressor:
            if self._beta_cal is not None:
                prob = self._beta_cal.transform(prob)

        # Apply Bayesian calibration tracker (skip for cross-sectional regressors —
        # tracker expects probability-scale inputs)
        if self.calibration_tracker is not None and not is_regressor:
            prob = self.calibration_tracker.adjusted_prob(prob)

        # Expert probabilities for stacking
        expert_probs: dict[str, float] = {"ml": prob}

        # Blend with Bayesian expert (regime model) if available
        if self._bayesian_expert is not None and self._bayesian_expert.is_fitted:
            macro_features = context.get("macro_bayesian") or {}
            bayesian_feature_names = self._bayesian_expert.feature_names
            try:
                bayesian_prob = self._bayesian_expert.predict_single(
                    macro_features,
                    bayesian_feature_names,
                )
                expert_probs["bayesian"] = bayesian_prob

                if hasattr(self, "_stacker") and self._stacker is not None:
                    prob = self._stacker.combine(expert_probs, ticker)
                else:
                    # H10 NOTE: 50/50 equal-weight blend is an intentional design
                    # choice for the no-stacker fallback. Equal weighting is the
                    # minimax-regret solution when relative expert quality is unknown.
                    # The DirichletStacker learns optimal weights when available.
                    prob = 0.5 * prob + 0.5 * bayesian_prob
            except Exception:
                logger.debug(
                    "Bayesian expert prediction failed, using XGBoost only",
                    exc_info=True,
                )

        # Blend with horizon ensemble if available
        ensemble_rank = None
        if self._horizon_ensemble is not None and self._horizon_ensemble.is_loaded:
            try:
                ensemble_result = self._horizon_ensemble.predict_all(features)
                ensemble_rank = ensemble_result.get("blended_rank")
                if ensemble_rank is not None:
                    # M19: Validate ensemble rank is in [0, 1]
                    ensemble_rank = float(np.clip(ensemble_rank, 0.0, 1.0))
                    expert_probs["ensemble"] = ensemble_rank
                    # Blend primary model with ensemble rank
                    w = self._ensemble_weight
                    prob = w * prob + (1.0 - w) * ensemble_rank
            except Exception:
                logger.debug("Horizon ensemble prediction failed", exc_info=True)

        # Slice 3: route through the EquitiesDLStacker if all of:
        # (a) caller passed use_dl_stacker=True at construction (default),
        # (b) stacker JSON bundle was loaded,
        # (c) at least one DL expert checkpoint was loaded,
        # (d) caller provided context["feature_sequence"] = (lookback, n_features).
        # When any condition is unmet, this block is a no-op and the v7
        # baseline path runs unchanged.
        stacker_weights: dict[str, float] | None = None
        if (
            self._use_dl_stacker
            and self._dl_stacker is not None
            and self._dl_experts
            and "feature_sequence" in context
            and context["feature_sequence"] is not None
        ):
            try:
                feature_seq = np.asarray(context["feature_sequence"], dtype=np.float32)
                if feature_seq.ndim == 2:
                    feature_seq = feature_seq[np.newaxis, ...]  # (1, L, F)
                stacker_scores: dict[str, float] = {"v7": float(prob)}
                for expert_id, expert in self._dl_experts.items():
                    try:
                        pred = expert.predict(feature_seq)
                        stacker_scores[expert_id] = float(np.asarray(pred).ravel()[0])
                    except Exception:
                        logger.debug(
                            "v8h DL expert %s prediction failed for %s",
                            expert_id,
                            ticker,
                            exc_info=True,
                        )
                # Need at least v7 + one DL expert for the stacker to add value.
                if len(stacker_scores) >= 2:
                    stacked = self._dl_stacker.combine(stacker_scores)
                    if np.isfinite(stacked):
                        prob = float(stacked)
                        expert_probs.update(stacker_scores)
                        expert_probs["dl_stacker"] = prob
                        stacker_weights = self._dl_stacker.weights()
            except Exception:
                logger.debug("v8h DL stacker inference failed for %s", ticker, exc_info=True)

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
        importances = None
        if hasattr(self._classifier, "feature_importances_"):
            importances = self._classifier.feature_importances_
        elif hasattr(self._classifier, "feature_importance"):
            # LightGBM Booster
            importances = self._classifier.feature_importance(importance_type="gain")
        if importances is not None:
            indexed = sorted(
                zip(feature_cols, importances),
                key=lambda x: x[1],
                reverse=True,
            )
            top5 = [(name, round(float(imp), 6)) for name, imp in indexed[:5]]

        # Confidence: based on fraction of features present
        # M4: Floor at 0.1 (10%) ensures XGBoost NaN-handling still produces
        # a weak signal even with sparse features. The floor prevents the
        # portfolio builder from ignoring stocks with few features entirely.
        feature_frac = features_present / features_total if features_total > 0 else 0.0
        confidence = max(0.1, min(1.0, feature_frac))

        # roadmap B2: drift_scale (>= 1.0) de-levers Kelly under feature drift
        # via directional.py; 1.0 (no monitor / no drift) = exact no-op.
        from sibyl.monitoring.drift_scale import drift_scale_for

        return {
            "probability": prob,
            "confidence": confidence,
            "drift_scale": drift_scale_for(self._psi_monitor, features),
            "raw_probability": raw_prob,
            "expert_probs": expert_probs,
            "features_present": features_present,
            "features_total": features_total,
            "feature_importance_top5": top5,
            "prob_lower": prob_lower,
            "prob_upper": prob_upper,
            "ensemble_rank": ensemble_rank,
            "stacker_weights": stacker_weights,
        }

    def _extract_features(self, ticker: str, context: dict[str, Any]) -> dict[str, float | None]:
        """Extract features using the equities feature extractor.

        Creates the extractor lazily on first call. DataFrames are pulled
        from the caller's context dict -- the model never fetches data.
        """
        if self._feature_extractor is None:
            from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

            self._feature_extractor = EquitiesFeatureExtractor()

        # C12: Pass ALL context parameters that the extractor accepts.
        # Previously ~60% of extractor params were not wired through.
        raw = self._feature_extractor.extract(
            prices=context.get("prices"),
            fundamentals=context.get("fundamentals"),
            llm_analysis=context.get("llm_analysis"),
            insider_signals=context.get("insider_signals"),
            macro=context.get("macro"),
            as_of=context.get("as_of"),
            sector_etf_prices=context.get("sector_etf_prices"),
            spy_prices=context.get("spy_prices"),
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
            grades_signals=context.get("grades_signals"),
            growth_signals=context.get("growth_signals"),
            peer_signals=context.get("peer_signals"),
            regime_features=context.get("regime_features"),
            options_iv_features=context.get("options_iv_features"),
            filings_data=context.get("filings_data"),
            kol_signals=context.get("kol_signals"),
            fundamentals_history=context.get("fundamentals_history"),
            ownership_composite=context.get("ownership_composite"),
            dark_pool_signals=context.get("dark_pool_signals"),
            uw_flow_signals=context.get("uw_flow_signals"),
            uw_congressional_signals=context.get("uw_congressional_signals"),
            uw_market_tide_signals=context.get("uw_market_tide_signals"),
            uw_insider_signals=context.get("uw_insider_signals"),
            uw_greeks_signals=context.get("uw_greeks_signals"),
            uw_volatility_signals=context.get("uw_volatility_signals"),
            uw_shorts_signals=context.get("uw_shorts_signals"),
            fmp_value_signals=context.get("fmp_value_signals"),
            uw_net_premium_signals=context.get("uw_net_premium_signals"),
            uw_max_pain_signals=context.get("uw_max_pain_signals"),
            uw_oi_change_signals=context.get("uw_oi_change_signals"),
            uw_options_volume_signals=context.get("uw_options_volume_signals"),
            uw_gamma_wall_signals=context.get("uw_gamma_wall_signals"),
            uw_inst_ownership_signals=context.get("uw_inst_ownership_signals"),
            uw_analyst_signals=context.get("uw_analyst_signals"),
            uw_seasonality_signals=context.get("uw_seasonality_signals"),
            uw_market_wide_signals=context.get("uw_market_wide_signals"),
            uw_earnings_signals=context.get("uw_earnings_signals"),
            fmp_extended_signals=context.get("fmp_extended_signals"),
        )
        result: dict[str, float | None] = {k: v for k, v in raw.items()}

        # gkx_* firm characteristics — shared builder, identical to training.
        # These carry ~28% of v7 importance and were NaN on every live
        # prediction before this wiring (present-at-train / NaN-at-serve skew).
        # PIT-safety: filter prices to <= as_of before the builder so a
        # historical-as_of scan can't compute gkx on future-inclusive prices
        # (plugin.get_prediction_context loads UNFILTERED history).
        prices_ctx = context.get("prices")
        if prices_ctx is not None and len(prices_ctx):
            from sibyl.domains.equities.firm_characteristics import compute_gkx_features

            as_of = context.get("as_of")
            prices_pit = prices_ctx
            if as_of is not None and "date" in getattr(prices_ctx, "columns", []):
                try:
                    prices_pit = prices_ctx[prices_ctx["date"] <= as_of]
                except Exception:
                    prices_pit = prices_ctx
            try:
                result.update(
                    compute_gkx_features(
                        prices_pit,
                        context.get("fundamentals"),
                        ticker,
                        str(as_of) if as_of is not None else "",
                        spy_prices=context.get("spy_prices"),
                    )
                )
            except Exception:
                logger.debug("gkx feature computation failed for %s", ticker, exc_info=True)

        # Earnings-event features — shared producer, identical to training.
        # The 4 event features (days_since_earnings, earnings_drift_5d/20d,
        # surprise_vs_history) are computed at train + tournament-score via
        # equity_feature_assembly.build_feature_row, but the live predict path
        # left them NaN (the extractor reads them from the fundamentals dict,
        # which never carries them live — the gkx-class present-at-train /
        # NaN-at-serve skew). Reuse the SAME EarningsFetcher.compute_earnings_
        # event_signals so train==score is guaranteed by shared code, not
        # hand-matched math. PIT-filter BOTH earnings and prices to <= as_of
        # (plugin.get_prediction_context loads UNFILTERED history). v7 itself
        # does not use these (frozen, not in feature_names) — this closes the
        # asymmetry so a *promoted* earnings challenger serves them non-NaN.
        earnings_ctx = context.get("earnings")
        if (
            earnings_ctx is not None
            and len(earnings_ctx)
            and prices_ctx is not None
            and len(prices_ctx)
        ):
            try:
                from sibyl.domains.equities.data.earnings_fetcher import (
                    EarningsFetcher,
                    naive_dates,
                    naive_ts,
                )

                # EquityDataStore loads dates as tz-AWARE UTC but the live as_of
                # (datetime.now(UTC)) and these frames must share a tz flavor or
                # the comparison raises → silent NaN. Strip BOTH sides to naive
                # (UTC wall, ordering-preserving → train-identical values), then
                # PIT-filter earnings AND prices to <= as_of (the FMP earnings
                # parquet carries the next *scheduled* earnings date; without the
                # filter last_earn lands in the future → NaN drift / leak).
                # Fail CLOSED: any error skips the block (leaves the 4 NaN) rather
                # than computing on an unfiltered, future-leaking frame.
                as_of_raw = context.get("as_of")
                as_of_e = naive_ts(as_of_raw) if as_of_raw is not None else None
                earn_pit = (
                    naive_dates(earnings_ctx)
                    if "date" in getattr(earnings_ctx, "columns", [])
                    else earnings_ctx
                )
                prices_pit_e = (
                    naive_dates(prices_ctx)
                    if "date" in getattr(prices_ctx, "columns", [])
                    else prices_ctx
                )
                if as_of_e is not None and "date" in getattr(earn_pit, "columns", []):
                    earn_pit = earn_pit[earn_pit["date"] <= as_of_e]
                if as_of_e is not None and "date" in getattr(prices_pit_e, "columns", []):
                    prices_pit_e = prices_pit_e[prices_pit_e["date"] <= as_of_e]
                if len(earn_pit):
                    result.update(
                        EarningsFetcher.compute_earnings_event_signals(
                            earn_pit.to_dict("records"), prices_pit_e, as_of=as_of_e
                        )
                    )
            except Exception:
                logger.debug("earnings-event computation failed for %s", ticker, exc_info=True)

        # Sector-relative features: computed from sector medians if provided.
        # At inference time, the scanner/pipeline passes sector_medians dict
        # with keys matching SECTOR_RELATIVE_BASES → median values.
        sector_medians = context.get("sector_medians")
        if sector_medians:
            from sibyl.domains.equities.trainer import EquitiesModelTrainer

            for base in EquitiesModelTrainer.SECTOR_RELATIVE_BASES:
                col = f"sr_{base}"
                val = result.get(base)
                med = sector_medians.get(base)
                if val is not None and med is not None:
                    fv = float(val)
                    fm = float(med)
                    if not (np.isnan(fv) or np.isnan(fm)):
                        result[col] = fv - fm

        return result

    @property
    def is_loaded(self) -> bool:
        """Whether model artifacts are loaded."""
        return self._loaded

    @property
    def model_metadata(self) -> dict[str, Any]:
        """Training metadata (accuracy, AUC, date, etc.)."""
        return dict(self._metadata)
