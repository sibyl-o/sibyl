"""Crypto prediction model — XGBoost ML with Black-Scholes baseline fallback.

When a trained model exists at model_dir/model.json, uses XGBoost classifier
with 51 engineered features. Otherwise falls back to a Black-Scholes digital
option price as the baseline:
    P(price > strike at expiry) = N(d2)

Usage:
    model = CryptoPredictionModel(model_dir="models/crypto_v1")
    model.load()  # Loads XGBoost if available, else BS baseline
    prob = model.predict("KXBTC-260215-T95000", metadata, prices=df)
"""

from __future__ import annotations

import json
import logging
import math
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.domains.base import ContractMetadata, PredictionModel
from sibyl.learning.calibration import BayesianCalibrationTracker
from sibyl.log_config import log_timing

logger = logging.getLogger(__name__)

# Default parameters
# M3: These defaults are used ONLY as Black-Scholes fallback when no live
# price data is available. They were set in Feb 2026 and will become stale.
# The model logs a staleness warning below if they are actually used.
DEFAULT_BTC_PRICE = 97_000.0  # Reasonable BTC price as of Feb 2026
DEFAULT_ETH_PRICE = 2_700.0
DEFAULT_BTC_VOL = 0.65  # Annualized realized vol (~65% for BTC)
DEFAULT_ETH_VOL = 0.75  # ETH slightly more volatile
DEFAULT_RISK_FREE = 0.045  # ~4.5% risk-free rate
_DEFAULT_PRICES_DATE = "2026-02"  # When these defaults were last calibrated


def _normal_cdf(x: float) -> float:
    """Standard normal CDF using math.erfc.

    M4: Returns 0.5 for NaN/inf inputs to prevent propagation.
    """
    if math.isnan(x) or math.isinf(x):
        return 0.5
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


class CryptoPredictionModel(PredictionModel):
    """Crypto prediction model — XGBoost ML with Black-Scholes fallback.

    On load():
        - If model_dir contains model.json + features.json, loads XGBoost
        - Otherwise falls back to parametric Black-Scholes digital option
    On predict_full():
        - ML path: extracts 53 features from price DataFrame, runs XGBoost
        - BS path: computes N(d2) from spot/strike/vol/tte
    """

    def __init__(
        self,
        model_dir: str = "",
        *,
        btc_price: float = DEFAULT_BTC_PRICE,
        eth_price: float = DEFAULT_ETH_PRICE,
        btc_vol: float = DEFAULT_BTC_VOL,
        eth_vol: float = DEFAULT_ETH_VOL,
        risk_free_rate: float = DEFAULT_RISK_FREE,
        interval: str = "1d",
    ) -> None:
        self._model_dir = model_dir
        self._spot_prices = {"BTC": btc_price, "ETH": eth_price}
        self._vols = {"BTC": btc_vol, "ETH": eth_vol}
        self._r = risk_free_rate
        self._interval = interval
        self._loaded = False
        self._xgb_model: Any = None
        self._feature_names: list[str] = []
        self._extractor: Any = None
        self._platt: dict[str, float] | None = None
        self._beta_cal: Any = None
        self._venn_abers: Any = None
        self._stacker: Any = None
        self._ensemble_models: list[Any] = []
        self._xgb_feature_names: list[str] | None = None
        self._meta_labeler: Any = None
        self._conformal: Any = None
        self._catboost_stacker: Any = None
        self._regime_moe_stacker: Any = None
        self._regime_conformal: Any = None
        self._tabpfn_expert: Any = None
        self._tft_expert: Any = None
        self._chronos_expert: Any = None
        self._patchtst_expert: Any = None
        self._mamba_expert: Any = None
        self._itransformer_expert: Any = None
        self._kan_expert: Any = None
        self._wavenet_expert: Any = None
        self._diffusion_expert: Any = None
        self._transformer_xl_expert: Any = None
        self._fincast_expert: Any = None
        self._gnn_expert: Any = None
        self._bayesian_expert: Any = None
        self._correlation_regime: Any = None
        self._hmm_detector: Any = None
        self._neural_regime: Any = None
        self._dx_bridge: Any = None  # Optional DXBridge for regime export to OCaml
        self._target_mode: str = "outcome"  # "outcome", "edge_residual", "edge_class"
        self._feature_history: deque[dict[str, float]] = deque(maxlen=30)
        self._last_features: dict[str, float] = {}  # Cached for feature health checks
        self.calibration_tracker: BayesianCalibrationTracker | None = None

    def load(self) -> None:
        """Load XGBoost model if available, otherwise use BS baseline."""
        if self._model_dir:
            model_path = Path(self._model_dir) / "model.json"
            features_path = Path(self._model_dir) / "features.json"

            if model_path.exists() and features_path.exists():
                import xgboost as xgb

                # Load model config (target_mode, etc.) if available
                config_path = Path(self._model_dir) / "model_config.json"
                if config_path.exists():
                    model_config = json.loads(config_path.read_text())
                    self._target_mode = model_config.get("target_mode", "outcome")
                    logger.info("Loaded model_config: target_mode=%s", self._target_mode)

                # Use regressor for edge_residual mode, classifier otherwise
                if self._target_mode == "edge_residual":
                    self._xgb_model = xgb.XGBRegressor()
                else:
                    self._xgb_model = xgb.XGBClassifier()
                self._xgb_model.load_model(str(model_path))
                self._feature_names = json.loads(features_path.read_text())

                # Handle models trained before the Boruta retrain fix:
                # XGBoost may expect more features than features.json lists.
                # Fall back to feature_importance.json keys for the full
                # training-time feature order.
                xgb_n = getattr(self._xgb_model, "n_features_in_", len(self._feature_names))
                if xgb_n != len(self._feature_names):
                    imp_path = Path(self._model_dir) / "feature_importance.json"
                    if imp_path.exists():
                        imp_data = json.loads(imp_path.read_text())
                        self._xgb_feature_names = list(imp_data.keys())
                        if len(self._xgb_feature_names) == xgb_n:
                            logger.warning(
                                "Feature count mismatch: features.json=%d, "
                                "XGBoost expects=%d. Using feature_importance.json "
                                "keys for inference (pre-retrain-fix model).",
                                len(self._feature_names),
                                xgb_n,
                            )
                        else:
                            # Importance file also doesn't match — block predictions (audit C-2)
                            self._xgb_feature_names = None
                            self._feature_mismatch_fatal = True
                            logger.error(
                                "Feature count mismatch unresolvable: features.json=%d, "
                                "XGBoost=%d, importance=%d — predictions BLOCKED",
                                len(self._feature_names),
                                xgb_n,
                                len(self._xgb_feature_names) if self._xgb_feature_names else 0,
                            )
                    else:
                        self._xgb_feature_names = None
                else:
                    self._xgb_feature_names = None

                from sibyl.domains.crypto.features.extractor import (
                    CryptoFeatureExtractor,
                )

                self._extractor = CryptoFeatureExtractor(
                    interval=self._interval,
                )

                # Load Platt calibration if available
                platt_path = Path(self._model_dir) / "platt.json"
                if platt_path.exists():
                    self._platt = json.loads(platt_path.read_text())
                    logger.info(
                        "Platt calibration loaded (coef=%.4f, intercept=%.4f)",
                        self._platt["coef"],
                        self._platt["intercept"],
                    )

                # Load beta calibration (preferred over Platt)
                beta_path = Path(self._model_dir) / "beta_cal.json"
                if beta_path.exists():
                    from sibyl.learning.beta_calibration import BetaCalibrator

                    self._beta_cal = BetaCalibrator.load(beta_path)
                    logger.info(
                        "Beta calibration loaded (a=%.4f, b=%.4f, c=%.4f)",
                        self._beta_cal.a,
                        self._beta_cal.b,
                        self._beta_cal.c,
                    )

                # Load Venn-ABERS calibrator if available
                venn_path = Path(self._model_dir) / "venn_abers.json"
                if venn_path.exists():
                    from sibyl.learning.venn_abers import VennAbersCalibrator

                    self._venn_abers = VennAbersCalibrator.load(venn_path)
                    logger.info("Venn-ABERS calibrator loaded from %s", venn_path)
                else:
                    self._venn_abers = None

                # Load Dirichlet stacker if available
                stacker_path = Path(self._model_dir) / "dirichlet_stacker.json"
                if stacker_path.exists():
                    from sibyl.learning.dirichlet_stacker import DirichletStacker

                    self._stacker = DirichletStacker.load(stacker_path)
                    # Apply directional discount to ChronosLite — it trains on
                    # 1-bar forward return (momentum proxy), not settlement.
                    _DIRECTIONAL_DISCOUNT = 0.5
                    if "chronos_lite" in self._stacker._alphas:
                        self._stacker._alphas["chronos_lite"] *= _DIRECTIONAL_DISCOUNT
                    logger.info("Dirichlet stacker loaded from %s", stacker_path)
                else:
                    self._stacker = None

                # Load ensemble models (seeds 42-46, diverse: XGBoost/LightGBM/CatBoost)
                self._ensemble_models = []
                for seed in [42, 43, 44, 45, 46]:
                    ens_path = Path(self._model_dir) / f"model_seed_{seed}.json"
                    meta_path = ens_path.with_suffix(".meta.json")
                    if ens_path.exists():
                        if meta_path.exists():
                            # New format: BaseLearner with type metadata
                            try:
                                from sibyl.learning.ensemble_base import BaseLearner

                                learner = BaseLearner.load(ens_path)
                                self._ensemble_models.append(learner)
                            except ImportError:
                                logger.debug("Could not load learner seed %d (missing dep)", seed)
                        else:
                            # Legacy format: raw XGBoost model file
                            ens = xgb.XGBClassifier()
                            ens.load_model(str(ens_path))
                            self._ensemble_models.append(ens)
                if len(self._ensemble_models) >= 2:
                    learner_types = []
                    for m in self._ensemble_models:
                        if hasattr(m, "learner_type"):
                            learner_types.append(m.learner_type)
                        else:
                            learner_types.append("xgboost")
                    type_counts: dict[str, int] = {}
                    for lt in learner_types:
                        type_counts[lt] = type_counts.get(lt, 0) + 1
                    type_summary = ", ".join(f"{k}={v}" for k, v in type_counts.items())
                    logger.info(
                        "Ensemble loaded: %d models (%s)",
                        len(self._ensemble_models),
                        type_summary,
                    )

                # Load meta-labeler if available
                meta_labeler_path = Path(self._model_dir) / "meta_labeler.json"
                if meta_labeler_path.exists():
                    from sibyl.learning.meta_labeler import MetaLabeler

                    self._meta_labeler = MetaLabeler.load(meta_labeler_path)
                    logger.info("Meta-labeler loaded from %s", meta_labeler_path)
                else:
                    self._meta_labeler = None

                # Load conformal predictor if available
                conformal_path = Path(self._model_dir) / "conformal.json"
                if conformal_path.exists():
                    from sibyl.learning.conformal_prediction import (
                        SplitConformalPredictor,
                    )

                    self._conformal = SplitConformalPredictor.load(conformal_path)
                    logger.info("Conformal predictor loaded from %s", conformal_path)
                else:
                    self._conformal = None

                # Load CatBoost meta-stacker if available
                catboost_stacker_path = Path(self._model_dir) / "catboost_stacker.cbm"
                if catboost_stacker_path.exists():
                    try:
                        from sibyl.learning.catboost_stacker import (
                            CatBoostMetaStacker,
                        )

                        self._catboost_stacker = CatBoostMetaStacker.load(
                            catboost_stacker_path,
                        )
                        logger.info(
                            "CatBoost meta-stacker loaded from %s",
                            catboost_stacker_path,
                        )
                    except ImportError:
                        logger.debug(
                            "catboost not installed, skipping meta-stacker",
                        )
                        self._catboost_stacker = None
                else:
                    self._catboost_stacker = None

                # Load Regime-MOE stacker if available (preferred over global CatBoost)
                regime_moe_dir = Path(self._model_dir) / "regime_moe"
                regime_moe_config_path = regime_moe_dir / "regime_moe_config.json"
                if regime_moe_config_path.exists():
                    try:
                        from sibyl.learning.regime_moe_stacker import (
                            RegimeMOEStacker,
                        )

                        self._regime_moe_stacker = RegimeMOEStacker.load(
                            Path(self._model_dir) / "regime_moe",
                        )
                        logger.info(
                            "Regime-MOE stacker loaded (%d regime specialists)",
                            len(self._regime_moe_stacker.regime_stackers),
                        )
                    except ImportError:
                        logger.debug("catboost not installed, skipping regime-MOE stacker")
                        self._regime_moe_stacker = None
                else:
                    self._regime_moe_stacker = None

                # Load Regime conformal predictor if available (preferred over global conformal)
                regime_conformal_path = Path(self._model_dir) / "regime_conformal.json"
                if regime_conformal_path.exists():
                    try:
                        from sibyl.learning.conformal_prediction import (
                            RegimeConformalPredictor,
                        )

                        self._regime_conformal = RegimeConformalPredictor.load(
                            regime_conformal_path,
                        )
                        logger.info(
                            "Regime conformal loaded (%d regime predictors)",
                            len(self._regime_conformal.regime_predictors),
                        )
                    except Exception:
                        logger.warning("Regime conformal load failed", exc_info=True)
                        self._regime_conformal = None
                else:
                    self._regime_conformal = None

                # Load TabPFN expert if available (optional dependency)
                tabpfn_dir = Path(self._model_dir) / "tabpfn"
                tabpfn_config_path = tabpfn_dir / "config.json"
                if tabpfn_config_path.exists():
                    try:
                        from sibyl.learning.tabpfn_expert import TabPFNExpert

                        self._tabpfn_expert = TabPFNExpert.load(tabpfn_dir)
                        logger.info(
                            "TabPFN expert loaded from %s",
                            tabpfn_dir,
                        )
                    except ImportError:
                        logger.debug(
                            "tabpfn not installed, skipping TabPFN expert",
                        )
                        self._tabpfn_expert = None
                    except Exception:
                        logger.warning(
                            "TabPFN expert load failed",
                            exc_info=True,
                        )
                        self._tabpfn_expert = None
                else:
                    self._tabpfn_expert = None

                # Load TFT expert if available (optional dependency)
                tft_dir = Path(self._model_dir) / "tft"
                tft_config_path = tft_dir / "config.json"
                if tft_config_path.exists():
                    try:
                        from sibyl.domains.crypto.tft_model import TFTCryptoModel

                        self._tft_expert = TFTCryptoModel.load(str(tft_dir))
                        logger.info("TFT expert loaded from %s", tft_dir)
                    except ImportError:
                        logger.debug("torch not installed, skipping TFT expert")
                        self._tft_expert = None
                    except Exception:
                        logger.warning("TFT expert load failed", exc_info=True)
                        self._tft_expert = None
                else:
                    self._tft_expert = None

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
                        logger.warning("ChronosLite expert load failed", exc_info=True)
                        self._chronos_expert = None
                else:
                    self._chronos_expert = None

                # Load PatchTST expert if available (optional dependency)
                patchtst_dir = Path(self._model_dir) / "patch_tst"
                patchtst_config_path = patchtst_dir / "config.json"
                if patchtst_config_path.exists():
                    try:
                        from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

                        self._patchtst_expert = PatchTSTModel.load(str(patchtst_dir))
                        logger.info("PatchTST expert loaded from %s", patchtst_dir)
                    except ImportError:
                        logger.debug("torch not installed, skipping PatchTST expert")
                        self._patchtst_expert = None
                    except Exception:
                        logger.warning("PatchTST expert load failed", exc_info=True)
                        self._patchtst_expert = None
                else:
                    self._patchtst_expert = None

                # Load Mamba expert if available (optional dependency)
                mamba_dir = Path(self._model_dir) / "mamba"
                mamba_config_path = mamba_dir / "config.json"
                if mamba_config_path.exists():
                    try:
                        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

                        self._mamba_expert = MambaCryptoModel.load(str(mamba_dir))
                        logger.info("Mamba expert loaded from %s", mamba_dir)
                    except ImportError:
                        logger.debug("torch not installed, skipping Mamba expert")
                        self._mamba_expert = None
                    except Exception:
                        logger.warning("Mamba expert load failed", exc_info=True)
                        self._mamba_expert = None
                else:
                    self._mamba_expert = None

                # Load iTransformer expert if available (optional dependency)
                itransformer_dir = Path(self._model_dir) / "itransformer"
                itransformer_config_path = itransformer_dir / "config.json"
                if itransformer_config_path.exists():
                    try:
                        from sibyl.domains.crypto.itransformer_model import (
                            ITransformerModel,
                        )

                        self._itransformer_expert = ITransformerModel.load(
                            str(itransformer_dir),
                        )
                        logger.info(
                            "iTransformer expert loaded from %s",
                            itransformer_dir,
                        )
                    except ImportError:
                        logger.debug(
                            "torch not installed, skipping iTransformer expert",
                        )
                        self._itransformer_expert = None
                    except Exception:
                        logger.warning(
                            "iTransformer expert load failed",
                            exc_info=True,
                        )
                        self._itransformer_expert = None
                else:
                    self._itransformer_expert = None

                # Load KAN expert if available (optional dependency)
                kan_dir = Path(self._model_dir) / "kan"
                kan_config_path = kan_dir / "config.json"
                if kan_config_path.exists():
                    try:
                        from sibyl.domains.crypto.kan_model import KANModel

                        self._kan_expert = KANModel.load(str(kan_dir))
                        logger.info("KAN expert loaded from %s", kan_dir)
                    except ImportError:
                        logger.debug(
                            "torch not installed, skipping KAN expert",
                        )
                        self._kan_expert = None
                    except Exception:
                        logger.warning(
                            "KAN expert load failed",
                            exc_info=True,
                        )
                        self._kan_expert = None
                else:
                    self._kan_expert = None

                # Load WaveNet expert if available (optional dependency)
                wavenet_dir = Path(self._model_dir) / "wavenet"
                wavenet_config_path = wavenet_dir / "config.json"
                if wavenet_config_path.exists():
                    try:
                        from sibyl.domains.crypto.wavenet_model import (
                            WaveNetCryptoModel,
                        )

                        self._wavenet_expert = WaveNetCryptoModel.load(
                            str(wavenet_dir),
                        )
                        logger.info("WaveNet expert loaded from %s", wavenet_dir)
                    except ImportError:
                        logger.debug(
                            "torch not installed, skipping WaveNet expert",
                        )
                        self._wavenet_expert = None
                    except Exception:
                        logger.warning(
                            "WaveNet expert load failed",
                            exc_info=True,
                        )
                        self._wavenet_expert = None
                else:
                    self._wavenet_expert = None

                # Load Diffusion expert if available (optional dependency)
                diffusion_dir = Path(self._model_dir) / "diffusion"
                diffusion_config_path = diffusion_dir / "config.json"
                if diffusion_config_path.exists():
                    try:
                        from sibyl.domains.crypto.diffusion_model import (
                            DiffusionForecaster,
                        )

                        self._diffusion_expert = DiffusionForecaster.load(
                            str(diffusion_dir),
                        )
                        logger.info("Diffusion expert loaded from %s", diffusion_dir)
                    except ImportError:
                        logger.debug(
                            "torch not installed, skipping Diffusion expert",
                        )
                        self._diffusion_expert = None
                    except Exception:
                        logger.warning(
                            "Diffusion expert load failed",
                            exc_info=True,
                        )
                        self._diffusion_expert = None
                else:
                    self._diffusion_expert = None

                # Load Transformer-XL expert if available (optional dependency)
                txl_dir = Path(self._model_dir) / "transformer_xl"
                txl_config_path = txl_dir / "config.json"
                if txl_config_path.exists():
                    try:
                        from sibyl.learning.transformer_expert import (
                            TransformerXLExpert,
                        )

                        self._transformer_xl_expert = TransformerXLExpert.load(
                            str(txl_dir),
                        )
                        logger.info(
                            "Transformer-XL expert loaded from %s",
                            txl_dir,
                        )
                    except ImportError:
                        logger.debug(
                            "torch not installed, skipping Transformer-XL expert",
                        )
                        self._transformer_xl_expert = None
                    except Exception:
                        logger.warning(
                            "Transformer-XL expert load failed",
                            exc_info=True,
                        )
                        self._transformer_xl_expert = None
                else:
                    self._transformer_xl_expert = None

                # Load FinCast expert if available (optional dependency)
                fincast_dir = Path(self._model_dir) / "fincast"
                fincast_config_path = fincast_dir / "config.json"
                if fincast_config_path.exists():
                    try:
                        from sibyl.domains.crypto.fincast_expert import (
                            FinCastExpert,
                        )

                        self._fincast_expert = FinCastExpert.load(
                            str(fincast_dir),
                        )
                        logger.info("FinCast expert loaded from %s", fincast_dir)
                    except ImportError:
                        logger.debug(
                            "torch not installed, skipping FinCast expert",
                        )
                        self._fincast_expert = None
                    except Exception:
                        logger.warning(
                            "FinCast expert load failed",
                            exc_info=True,
                        )
                        self._fincast_expert = None
                else:
                    self._fincast_expert = None

                # Load GNN expert if available (optional dependency)
                gnn_dir = Path(self._model_dir) / "gnn"
                gnn_config_path = gnn_dir / "config.json"
                if gnn_config_path.exists():
                    try:
                        from sibyl.domains.crypto.gnn_model import (
                            GNNCryptoModel,
                        )

                        self._gnn_expert = GNNCryptoModel.load(
                            str(gnn_dir),
                        )
                        logger.info("GNN expert loaded from %s", gnn_dir)
                    except ImportError:
                        logger.debug(
                            "torch not installed, skipping GNN expert",
                        )
                        self._gnn_expert = None
                    except Exception:
                        logger.warning(
                            "GNN expert load failed",
                            exc_info=True,
                        )
                        self._gnn_expert = None
                else:
                    self._gnn_expert = None

                # Load CorrelationRegimeDetector if saved
                corr_regime_path = Path(self._model_dir) / "correlation_regime.json"
                if corr_regime_path.exists():
                    try:
                        from sibyl.learning.correlation_regime import (
                            CorrelationRegimeDetector,
                        )

                        self._correlation_regime = CorrelationRegimeDetector.load(
                            corr_regime_path,
                        )
                        logger.info("CorrelationRegimeDetector loaded")
                    except ImportError:
                        logger.debug("hmmlearn not installed, skipping correlation regime")
                        self._correlation_regime = None
                    except Exception:
                        logger.warning("CorrelationRegimeDetector load failed", exc_info=True)
                        self._correlation_regime = None

                # Load HMMRegimeDetector if saved (for hmm_regime features)
                hmm_path = Path(self._model_dir) / "hmm_regime.json"
                if hmm_path.exists():
                    try:
                        from sibyl.learning.hmm_regime import HMMRegimeDetector

                        self._hmm_detector = HMMRegimeDetector.load(hmm_path)
                        logger.info("HMMRegimeDetector loaded")
                    except ImportError:
                        logger.debug("hmmlearn not installed, skipping HMM regime")
                        self._hmm_detector = None
                    except Exception:
                        logger.warning("HMMRegimeDetector load failed", exc_info=True)
                        self._hmm_detector = None

                # Load NeuralRegimeDetector if saved (optional torch dep)
                neural_regime_dir = Path(self._model_dir) / "neural_regime"
                neural_regime_config = neural_regime_dir / "config.json"
                if neural_regime_config.exists():
                    try:
                        from sibyl.learning.neural_regime import NeuralRegimeDetector

                        self._neural_regime = NeuralRegimeDetector.load(
                            str(neural_regime_dir),
                        )
                        logger.info("NeuralRegimeDetector loaded")
                    except ImportError:
                        logger.debug("torch not installed, skipping neural regime")
                        self._neural_regime = None
                    except Exception:
                        logger.warning("NeuralRegimeDetector load failed", exc_info=True)
                        self._neural_regime = None

                # Load Bayesian expert if available
                bayesian_dir = Path(self._model_dir) / "bayesian"
                if (bayesian_dir / "posterior.json").exists():
                    try:
                        from sibyl.domains.crypto.bayesian_expert import (
                            CryptoBayesianExpert,
                        )

                        self._bayesian_expert = CryptoBayesianExpert.load(bayesian_dir)
                        logger.info("Crypto Bayesian expert loaded from %s", bayesian_dir)
                    except Exception:
                        logger.warning("Crypto Bayesian expert load failed", exc_info=True)
                        self._bayesian_expert = None

                logger.info(
                    "Crypto ML model loaded from %s (%d features)",
                    self._model_dir,
                    len(self._feature_names),
                )
                self._loaded = True
                return

        # Fallback to baseline
        self._loaded = True
        logger.info(
            "Crypto baseline model loaded (BTC=$%.0f vol=%.0f%%, ETH=$%.0f vol=%.0f%%)",
            self._spot_prices["BTC"],
            self._vols["BTC"] * 100,
            self._spot_prices["ETH"],
            self._vols["ETH"] * 100,
        )

    def unload(self) -> None:
        self._loaded = False
        self._xgb_model = None
        self._feature_names = []
        self._feature_history.clear()  # M5: Clear deque to free memory on unload
        self._xgb_feature_names = None
        self._extractor = None
        self._platt = None
        self._beta_cal = None
        self._venn_abers = None
        self._stacker = None
        self._ensemble_models = []
        self._meta_labeler = None
        self._conformal = None
        self._catboost_stacker = None
        self._regime_moe_stacker = None
        self._regime_conformal = None
        self._tabpfn_expert = None
        self._tft_expert = None
        self._patchtst_expert = None
        self._mamba_expert = None
        self._itransformer_expert = None
        self._kan_expert = None
        self._wavenet_expert = None
        self._diffusion_expert = None
        self._transformer_xl_expert = None
        self._fincast_expert = None
        self._gnn_expert = None
        self._bayesian_expert = None
        self._chronos_expert = None
        self._correlation_regime = None
        self._hmm_detector = None
        self._neural_regime = None

    @property
    def meta_labeler(self) -> Any:
        """Return the loaded MetaLabeler, or None if not available.

        Used by the factory to inject into DirectionalStrategy as the
        meta_classifier for trade quality filtering.
        """
        return self._meta_labeler

    @property
    def is_ml(self) -> bool:
        """Whether the ML model is loaded (vs BS baseline)."""
        return self._xgb_model is not None

    def set_spot_price(self, asset: str, price: float) -> None:
        """Update the spot price for an asset (for live trading).

        Raises:
            ValueError: If price is NaN, negative, or zero.
        """
        if not isinstance(price, (int, float)) or math.isnan(price) or price <= 0:
            raise ValueError(
                f"set_spot_price: price must be > 0, got {price} for {asset}"
            )
        self._spot_prices[asset.upper()] = price

    def set_volatility(self, asset: str, vol: float) -> None:
        """Update the volatility for an asset."""
        self._vols[asset.upper()] = vol

    def _build_feature_sequence(
        self,
        lookback: int,
        context: dict[str, Any],
    ) -> np.ndarray:
        """Build (lookback, features) array for DL expert inference.

        Priority: feature_history deque → context _feature_sequence → cold-start tile.
        Always returns a valid array (never None) so callers can pass directly to
        predict_single().
        """
        # Priority 1: build from accumulated feature history
        if len(self._feature_history) >= lookback:
            rows = [
                [fh.get(f, float("nan")) for f in self._feature_names]
                for fh in list(self._feature_history)[-lookback:]
            ]
            return np.array(rows, dtype=np.float32)

        # Priority 2: context-provided sequence (from plugin)
        ctx_seq = context.get("_feature_sequence")
        if ctx_seq is not None:
            return np.asarray(ctx_seq)

        # Priority 3: cold start — tile current features (degraded mode)
        # H1: Log warning when tiling — DL experts should check _cold_start flag
        logger.warning(
            "Cold-start: tiling features for DL expert (history=%d < lookback=%d)",
            len(self._feature_history),
            lookback,
        )
        feat_dict = context.get("_current_features", {})
        feat_vec = np.array(
            [feat_dict.get(f, float("nan")) for f in self._feature_names],
            dtype=np.float32,
        )
        context["_cold_start"] = True  # Signal callers to skip DL experts
        return np.tile(feat_vec, (lookback, 1))

    def predict(self, contract_id: str, metadata: ContractMetadata, **context: Any) -> float:
        result = self.predict_full(contract_id, metadata, **context)
        prob = result.get("probability")
        if prob is None:
            logger.warning("predict(): probability missing from result for %s", contract_id)
            return 0.5
        return float(prob)

    def predict_full(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> dict[str, Any]:
        if not self._loaded:
            self.load()

        # Sync spot price from prediction context (overrides hardcoded default)
        spot_price = context.get("spot_price")
        if spot_price is not None and spot_price > 0:
            asset = metadata.extra.get("asset", "BTC")
            self._spot_prices[asset] = spot_price
        else:
            # M3: Warn if using hardcoded default prices (stale since _DEFAULT_PRICES_DATE)
            asset = metadata.extra.get("asset", "BTC")
            if self._spot_prices.get(asset) in (DEFAULT_BTC_PRICE, DEFAULT_ETH_PRICE):
                logger.warning(
                    "Using hardcoded default price for %s ($%.0f from %s) — "
                    "live price data unavailable, BS baseline may be stale",
                    asset,
                    self._spot_prices[asset],
                    _DEFAULT_PRICES_DATE,
                )

        # ML path: use XGBoost if model loaded and price data available
        if self._xgb_model is not None:
            result = self._predict_ml(metadata, **context)
            if result is not None:
                # Combine experts: CatBoost meta-stacker > Dirichlet stacker
                bs_result = self._predict_baseline(metadata, **context)
                ml_prob = result["probability"]
                bs_prob = bs_result["probability"]

                # Add options-implied expert if chain data is available
                options_prob = self._get_options_implied_prob(
                    metadata,
                    context,
                )
                if options_prob is not None:
                    result["options_implied_prob"] = options_prob
                    # Divergence vs ML prob (for signal metadata and standalone signal)
                    result["options_divergence_pct"] = round(
                        abs(options_prob - ml_prob) * 100,
                        2,
                    )

                # TabPFN expert prediction (optional)
                tabpfn_prob: float | None = None
                if self._tabpfn_expert is not None and self._tabpfn_expert.is_fitted:
                    try:
                        tabpfn_prob = self._tabpfn_expert.predict_single(
                            result.get("_features", {}),
                            self._feature_names,
                        )
                        result["tabpfn_prob"] = tabpfn_prob
                    except Exception:
                        logger.debug(
                            "TabPFN prediction failed",
                            exc_info=True,
                        )

                # Prepare context dict for _build_feature_sequence
                _seq_ctx: dict[str, Any] = dict(context)
                _seq_ctx["_current_features"] = result.get("_features", {})
                # H1: Check if we have real history or will cold-start tile
                _has_real_history = (
                    len(self._feature_history) > 0
                    or context.get("_feature_sequence") is not None
                )

                # TFT expert prediction (optional, needs feature sequence)
                tft_prob: float | None = None
                if (
                    self._tft_expert is not None
                    and self._tft_expert.is_fitted
                    and _has_real_history
                ):
                    try:
                        feature_seq = self._build_feature_sequence(
                            self._tft_expert.lookback,
                            _seq_ctx,
                        )
                        tft_prob = self._tft_expert.predict_single(feature_seq)
                        result["tft_prob"] = tft_prob
                    except Exception:
                        logger.debug(
                            "TFT prediction failed",
                            exc_info=True,
                        )

                # PatchTST expert prediction (optional, needs feature sequence)
                patchtst_prob: float | None = None
                if (
                    self._patchtst_expert is not None
                    and self._patchtst_expert.is_fitted
                    and _has_real_history
                ):
                    try:
                        feature_seq = self._build_feature_sequence(
                            self._patchtst_expert.lookback,
                            _seq_ctx,
                        )
                        patchtst_prob = self._patchtst_expert.predict_single(
                            feature_seq,
                        )
                        result["patchtst_prob"] = patchtst_prob
                    except Exception:
                        logger.debug(
                            "PatchTST prediction failed",
                            exc_info=True,
                        )

                # Mamba expert prediction (optional, needs feature sequence)
                mamba_prob: float | None = None
                if (
                    self._mamba_expert is not None
                    and self._mamba_expert.is_fitted
                    and _has_real_history
                ):
                    try:
                        feature_seq = self._build_feature_sequence(
                            self._mamba_expert.lookback,
                            _seq_ctx,
                        )
                        mamba_prob = self._mamba_expert.predict_single(
                            feature_seq,
                        )
                        result["mamba_prob"] = mamba_prob
                    except Exception:
                        logger.debug(
                            "Mamba prediction failed",
                            exc_info=True,
                        )

                # iTransformer expert prediction (optional, needs feature sequence)
                itransformer_prob: float | None = None
                if (
                    self._itransformer_expert is not None
                    and self._itransformer_expert.is_fitted
                    and _has_real_history
                ):
                    try:
                        feature_seq = self._build_feature_sequence(
                            self._itransformer_expert.lookback,
                            _seq_ctx,
                        )
                        itransformer_prob = self._itransformer_expert.predict_single(feature_seq)
                        result["itransformer_prob"] = itransformer_prob
                    except Exception:
                        logger.debug(
                            "iTransformer prediction failed",
                            exc_info=True,
                        )

                # KAN expert prediction (optional, needs feature sequence)
                kan_prob: float | None = None
                if (
                    self._kan_expert is not None
                    and self._kan_expert.is_fitted
                    and _has_real_history
                ):
                    try:
                        feature_seq = self._build_feature_sequence(
                            self._kan_expert.lookback,
                            _seq_ctx,
                        )
                        kan_prob = self._kan_expert.predict_single(feature_seq)
                        result["kan_prob"] = kan_prob
                    except Exception:
                        logger.debug(
                            "KAN prediction failed",
                            exc_info=True,
                        )

                # WaveNet expert prediction (optional, needs feature sequence)
                wavenet_prob: float | None = None
                if (
                    self._wavenet_expert is not None
                    and self._wavenet_expert.is_fitted
                    and _has_real_history
                ):
                    try:
                        feature_seq = self._build_feature_sequence(
                            self._wavenet_expert.config.lookback,
                            _seq_ctx,
                        )
                        wavenet_prob = self._wavenet_expert.predict_single(
                            feature_seq,
                        )
                        result["wavenet_prob"] = wavenet_prob
                    except Exception:
                        logger.debug(
                            "WaveNet prediction failed",
                            exc_info=True,
                        )

                # Diffusion expert prediction (optional, needs feature sequence)
                diffusion_prob: float | None = None
                if (
                    self._diffusion_expert is not None
                    and self._diffusion_expert.is_fitted
                    and _has_real_history
                ):
                    try:
                        feature_seq = self._build_feature_sequence(
                            self._diffusion_expert.config.lookback,
                            _seq_ctx,
                        )
                        diffusion_prob = self._diffusion_expert.predict_single(
                            feature_seq,
                        )
                        result["diffusion_prob"] = diffusion_prob
                    except Exception:
                        logger.debug(
                            "Diffusion prediction failed",
                            exc_info=True,
                        )

                # Transformer-XL expert prediction (optional, needs feature sequence)
                transformer_xl_prob: float | None = None
                if (
                    self._transformer_xl_expert is not None
                    and self._transformer_xl_expert.is_fitted
                    and _has_real_history
                ):
                    try:
                        feature_seq = self._build_feature_sequence(
                            self._transformer_xl_expert.config.lookback,
                            _seq_ctx,
                        )
                        transformer_xl_prob = self._transformer_xl_expert.predict_single(
                            feature_seq
                        )
                        result["transformer_xl_prob"] = transformer_xl_prob
                    except Exception:
                        logger.debug(
                            "Transformer-XL prediction failed",
                            exc_info=True,
                        )

                # FinCast expert prediction (optional, needs feature sequence)
                fincast_prob: float | None = None
                if (
                    self._fincast_expert is not None
                    and self._fincast_expert.is_fitted
                    and _has_real_history
                ):
                    try:
                        feature_seq = self._build_feature_sequence(
                            self._fincast_expert.config.lookback,
                            _seq_ctx,
                        )
                        fincast_prob = self._fincast_expert.predict_single(
                            feature_seq,
                        )
                        result["fincast_prob"] = fincast_prob
                    except Exception:
                        logger.debug(
                            "FinCast prediction failed",
                            exc_info=True,
                        )

                # GNN expert prediction (optional, needs feature sequence)
                gnn_prob: float | None = None
                if (
                    self._gnn_expert is not None
                    and self._gnn_expert.is_fitted
                    and _has_real_history
                ):
                    try:
                        feature_seq = self._build_feature_sequence(
                            self._gnn_expert.config.lookback,
                            _seq_ctx,
                        )
                        gnn_prob = self._gnn_expert.predict_single(feature_seq)
                        result["gnn_prob"] = gnn_prob
                    except Exception:
                        logger.debug(
                            "GNN prediction failed",
                            exc_info=True,
                        )

                # ChronosLite expert prediction (optional, needs OHLCV sequence)
                chronos_prob: float | None = None
                if self._chronos_expert is not None and self._chronos_expert.is_fitted:
                    try:
                        ohlcv_seq = context.get("_ohlcv_sequence")
                        if ohlcv_seq is not None:
                            chronos_prob = self._chronos_expert.predict_single(
                                ohlcv_seq,
                            )
                            result["chronos_prob"] = chronos_prob
                        else:
                            logger.debug(
                                "No _ohlcv_sequence in context, skipping ChronosLite",
                            )
                    except Exception:
                        logger.debug(
                            "ChronosLite prediction failed",
                            exc_info=True,
                        )

                # Bayesian expert prediction (optional, uses feature dict)
                bayesian_prob: float | None = None
                if self._bayesian_expert is not None and self._bayesian_expert.is_fitted:
                    try:
                        bayesian_prob = self._bayesian_expert.predict_single(
                            result.get("_features", {}),
                            self._bayesian_expert.feature_names,
                        )
                        result["bayesian_prob"] = bayesian_prob
                    except Exception:
                        logger.debug(
                            "Bayesian prediction failed",
                            exc_info=True,
                        )

                # ── Expert failure summary ──
                _expert_results = {
                    "options": options_prob,
                    "tabpfn": tabpfn_prob,
                    "tft": tft_prob,
                    "chronos_lite": chronos_prob,
                    "patch_tst": patchtst_prob,
                    "mamba": mamba_prob,
                    "itransformer": itransformer_prob,
                    "kan": kan_prob,
                    "wavenet": wavenet_prob,
                    "diffusion": diffusion_prob,
                    "transformer_xl": transformer_xl_prob,
                    "fincast": fincast_prob,
                    "gnn": gnn_prob,
                    "bayesian": bayesian_prob,
                }
                _active = [k for k, v in _expert_results.items() if v is not None]
                _failed = [k for k, v in _expert_results.items() if v is None]
                if _failed:
                    logger.warning(
                        "%d/%d DL experts failed for %s: %s",
                        len(_failed),
                        len(_expert_results),
                        contract_id,
                        ", ".join(_failed),
                    )
                result["expert_failures"] = len(_failed)
                result["active_experts"] = _active

                # ── Stacker disabled (expert panel consensus 2026-04-05) ──
                # The RegimeMOE/CatBoost/Dirichlet stackers were trained on
                # 16 expert inputs but in production only receive {ml, bs}
                # because 0/15 DL experts are trained.  With 2 inputs a
                # stacker produces miscalibrated probabilities and false
                # confidence.  Use raw XGBoost + BetaCalibrator until ≥5
                # diverse experts are trained and validated.
                #
                # The raw calibrated XGBoost probability in result["probability"]
                # (set by _predict_ml) is used directly.
                result["ml_prob"] = ml_prob
                result["bs_prob"] = bs_prob
                result["stacker_disabled"] = True
                result["should_trade"] = True
                # Propagate cross-asset correlation from live context
                # (computed by EWMACorrelationTracker in plugin)
                if "cross_asset_correlation" in context:
                    result["cross_asset_correlation"] = context["cross_asset_correlation"]
                    # Update correlation regime detector if loaded
                    if self._correlation_regime is not None:
                        corr_val = context["cross_asset_correlation"]
                        if isinstance(corr_val, (int, float)):
                            self._correlation_regime.update(corr_val)
                            result["correlation_regime"] = self._correlation_regime.predict()
                return result
            # Fall through — ML pipeline failed (no price data, too many NaN, etc.)

        # Hard stop: do NOT trade on Black-Scholes alone.  BS is a naive
        # pricing model that systematically misprices crypto binary options.
        # Return a diagnostic-only baseline (should_trade=False) so callers
        # can log the BS estimate without acting on it.
        logger.warning(
            "ML prediction unavailable for %s — returning should_trade=False "
            "(BS baseline for diagnostics only)",
            contract_id,
        )
        self._ml_fallback_count = getattr(self, "_ml_fallback_count", 0) + 1
        baseline = self._predict_baseline(metadata, **context)
        baseline["should_trade"] = False
        baseline["ml_unavailable"] = True
        baseline["ml_fallback_count"] = self._ml_fallback_count
        return baseline

    def _predict_ml(self, metadata: ContractMetadata, **context: Any) -> dict[str, Any] | None:
        """ML prediction using XGBoost and engineered features.

        Requires ``prices`` (pd.DataFrame with OHLCV) in context.
        Returns None if features can't be extracted (caller falls back to BS).
        """
        import pandas as pd

        # Block predictions if feature mismatch is unresolvable (audit C-2)
        if getattr(self, "_feature_mismatch_fatal", False):
            logger.warning("_predict_ml: BLOCKED — unresolvable feature count mismatch")
            return None

        prices = context.get("prices")
        if prices is None or not isinstance(prices, pd.DataFrame) or prices.empty:
            logger.warning(
                "_predict_ml: no price data (prices=%s)",
                type(prices).__name__,
            )
            return None

        as_of = context.get("as_of", datetime.now(UTC))

        # Compute HMM regime from recent prices (if detector loaded)
        hmm_regime: dict[str, float] | None = None
        if self._hmm_detector is not None:
            try:
                hmm_regime = self._hmm_detector.predict(prices["close"].values)
            except Exception:
                logger.debug("HMM regime prediction failed", exc_info=True)

        # Export regime state to OCaml DX via IPC bridge
        if hmm_regime is not None and self._dx_bridge is not None:
            try:
                direction = int(hmm_regime.get("regime", 1))
                probs = [
                    float(hmm_regime.get("bull_prob", 0.333)),
                    float(hmm_regime.get("neutral_prob", 0.334)),
                    float(hmm_regime.get("bear_prob", 0.333)),
                ]
                realized_vol = float(hmm_regime.get("realized_vol", 0.0))
                self._dx_bridge.write_regime(
                    direction=direction,
                    probs=probs,
                    realized_vol=realized_vol,
                    source="hmm_v1",
                )
            except Exception:
                logger.debug("DX regime export failed", exc_info=True)

        with log_timing(logger, "feature_extraction", level="debug"):
            features = self._extractor.extract(
                prices,
                metadata,
                as_of,
                funding_rates=context.get("funding_rates"),
                open_interest=context.get("open_interest"),
                implied_vol=context.get("implied_vol"),
                macro=context.get("macro"),
                cross_asset_prices=context.get("cross_asset_prices"),
                fear_greed=context.get("fear_greed"),
                hmm_regime=hmm_regime,
                options_chain=context.get("options_chain"),
                cross_asset_iv=context.get("cross_asset_iv"),
                coinmetrics_data=context.get("coinmetrics_data"),
                exchange_flow_data=context.get("exchange_flow_data"),
                defi_data=context.get("defi_data"),
                onchain_data=context.get("onchain_data"),
                social_sentiment=context.get("social_sentiment"),
                adverse_selection_score=context.get("adverse_selection_score"),
                dollar_bar_data=context.get("dollar_bar_data"),
                ipc_vol_regime=context.get("ipc_vol_regime"),
                ipc_vol_arb=context.get("ipc_vol_arb"),
            )

        # NeuralRegime inference (inject into features dict, NOT into XGBoost)
        if self._neural_regime is not None:
            try:
                nr_result = self._neural_regime.predict_from_prices(
                    prices["close"].values,
                )
                features["neural_regime"] = nr_result.get("regime", float("nan"))
                features["neural_bull_prob"] = nr_result.get("bull_prob", float("nan"))
                features["neural_neutral_prob"] = nr_result.get("neutral_prob", float("nan"))
                features["neural_bear_prob"] = nr_result.get("bear_prob", float("nan"))
            except Exception:
                logger.debug("NeuralRegime inference failed", exc_info=True)

        # Accumulate features for TFT sequence (rolling window)
        self._feature_history.append(features)

        # Build feature vector in correct order.
        # Use _xgb_feature_names when XGBoost expects more features than
        # features.json lists (pre-retrain-fix models like v10/v11).
        xgb_cols = self._xgb_feature_names or self._feature_names
        X = np.array([[features.get(f, float("nan")) for f in xgb_cols]])

        # Skip if too many NaNs (insufficient price data).
        # Threshold is 75% — supplementary features (macro, options, DeFi,
        # on-chain, social) are NaN when data sources are absent, which is
        # expected. XGBoost handles NaN natively via learned split directions.
        nan_count = int(np.isnan(X).sum())
        if nan_count > len(xgb_cols) * 3 // 4:
            logger.warning(
                "_predict_ml: too many NaN features (%d/%d), skipping ML",
                nan_count,
                len(xgb_cols),
            )
            return None

        # Replace inf with NaN — XGBoost handles NaN natively via
        # learned split directions (better than filling with 0.0)
        X = np.where(np.isinf(X), np.nan, X)

        # Ensemble prediction: average probabilities across all seed models
        ensemble_std = None
        if self._target_mode == "edge_residual":
            # Regressor: output is residual (actual - bs_prob).
            # Add BS baseline to get final probability.
            residual = float(self._xgb_model.predict(X)[0])
            bs_result = self._predict_baseline(metadata, **context)
            bs_prob = bs_result.get("probability", 0.5)
            prob = max(0.01, min(0.99, bs_prob + residual))
        elif len(self._ensemble_models) >= 2:
            ens_probs = [float(m.predict_proba(X)[0, 1]) for m in self._ensemble_models]
            prob = float(np.mean(ens_probs))
            ensemble_std = float(np.std(ens_probs))
        else:
            prob = float(self._xgb_model.predict_proba(X)[0, 1])

        # Apply calibration: beta cal (preferred) > Platt (legacy fallback)
        if self._beta_cal is not None:
            prob = self._beta_cal.transform(prob)
        elif self._platt is not None:
            prob_clipped = max(1e-7, min(1.0 - 1e-7, prob))
            logit = math.log(prob_clipped / (1.0 - prob_clipped))
            calibrated = 1.0 / (
                1.0 + math.exp(-(self._platt["coef"] * logit + self._platt["intercept"]))
            )
            prob = calibrated

        if self.calibration_tracker is not None:
            prob = self.calibration_tracker.adjusted_prob(prob)
            # M6: Clip calibration tracker output to valid probability range.
            # The tracker's adjustment is additive and could push outside [0, 1].
            prob = max(0.01, min(0.99, prob))

        contract_type = metadata.contract_type
        if contract_type == "price_below":
            prob = 1.0 - prob

        prob = max(0.01, min(0.99, prob))

        # Conformal prediction interval from Venn-ABERS
        prob_lower = None
        prob_upper = None
        if self._venn_abers is not None:
            try:
                prob_lower, prob_upper = self._venn_abers.predict_interval(prob)
            except Exception:
                logger.debug("Venn-ABERS interval failed", exc_info=True)

        # Conformal prediction interval: regime-aware > global > none
        conformal_lower = None
        conformal_upper = None
        hmm_regime_val = features.get("hmm_regime")
        regime_int = None
        is_nan = isinstance(hmm_regime_val, float) and math.isnan(hmm_regime_val)
        if hmm_regime_val is not None and not is_nan:
            regime_int = int(hmm_regime_val)
        if self._regime_conformal is not None and self._regime_conformal.fitted:
            try:
                ci = self._regime_conformal.predict_interval(prob, regime=regime_int)
                conformal_lower, conformal_upper = ci.lower, ci.upper
            except Exception:
                logger.debug("Regime conformal interval failed", exc_info=True)
        elif self._conformal is not None:
            try:
                ci = self._conformal.predict_interval(prob)
                conformal_lower, conformal_upper = ci.lower, ci.upper
            except Exception:
                logger.debug("Conformal interval failed", exc_info=True)

        # L4: ML confidence is simply abs(prob - 0.5) * 2, mapping [0.5, 1.0]
        # to [0.0, 1.0]. This is a deliberate simplification: in binary
        # prediction markets, model decisiveness (distance from 50/50) is a
        # reasonable proxy for confidence. More sophisticated measures
        # (ensemble disagreement, posterior width) are captured in separate
        # fields (ensemble_std, prob_lower/prob_upper).
        raw_confidence = abs(prob - 0.5) * 2.0  # 0.0-1.0 scale
        confidence = max(0.2, min(0.9, 0.3 + raw_confidence))

        # Identify top 5 features by absolute value for signal metadata
        top_features: dict[str, float] = {}
        if features:
            sorted_feats = sorted(
                ((k, v) for k, v in features.items() if isinstance(v, (int, float)) and v == v),
                key=lambda kv: abs(kv[1]),
                reverse=True,
            )
            top_features = {k: round(float(v), 6) for k, v in sorted_feats[:5]}

        asset = metadata.extra.get("asset", "BTC")
        spot = self._spot_prices.get(asset, 0.0)
        tte = self._time_to_expiry(metadata)

        result = {
            "probability": prob,
            "confidence": confidence,
            "prob_lower": prob_lower,
            "prob_upper": prob_upper,
            "conformal_lower": conformal_lower,
            "conformal_upper": conformal_upper,
            "model_type": "crypto_ml",
            "asset": asset,
            "strike": metadata.extra.get("strike", 0),
            "spot": spot,
            "tte_years": round(tte, 6),
            "vol": self._vols.get(asset, DEFAULT_BTC_VOL),
            "top_features": top_features,
            "n_features": len(self._feature_names),
            "_features": features,  # private: used by TabPFN in predict_full + health checks
        }
        if ensemble_std is not None:
            result["ensemble_std"] = round(ensemble_std, 6)
            result["ensemble_uncertainty"] = round(ensemble_std, 6)
            # H6: Surface ensemble disagreement as explicit metric
            result["ensemble_disagreement"] = round(ensemble_std, 6)
            if ensemble_std > 0.10:
                logger.warning(
                    "High ensemble disagreement: std=%.4f (prob=%.4f, asset=%s) — "
                    "predictions may be unreliable",
                    ensemble_std,
                    prob,
                    metadata.extra.get("asset", "unknown"),
                )

        # Propagate HMM regime state for regime-dependent Kelly sizing
        hmm_regime_val = features.get("hmm_regime")
        if hmm_regime_val is not None:
            result["hmm_regime"] = hmm_regime_val
            result["hmm_bull_prob"] = features.get("hmm_bull_prob", float("nan"))
            result["hmm_bear_prob"] = features.get("hmm_bear_prob", float("nan"))

        # Propagate neural regime state (for strategy/risk consumers)
        neural_regime_val = features.get("neural_regime")
        if neural_regime_val is not None:
            result["neural_regime"] = neural_regime_val
            result["neural_bull_prob"] = features.get("neural_bull_prob", float("nan"))
            result["neural_neutral_prob"] = features.get("neural_neutral_prob", float("nan"))
            result["neural_bear_prob"] = features.get("neural_bear_prob", float("nan"))

        # Cache features for feature health checks (risk gate)
        self._last_features = dict(features)

        return result

    def _predict_baseline(self, metadata: ContractMetadata, **context: Any) -> dict[str, Any]:
        """Black-Scholes digital option baseline prediction.

        Vol priority: live IV > 30d realized vol from prices > asset default.
        """
        asset = metadata.extra.get("asset", "BTC")
        strike = metadata.extra.get("strike", 0)
        contract_type = metadata.contract_type

        spot = self._spot_prices.get(asset, 0.0)  # No BTC fallback for other assets (audit C-7)

        # Vol priority: live IV > 30d realized vol from prices > hardcoded default
        implied_vol = context.get("implied_vol")
        if implied_vol is not None and implied_vol > 0:
            vol = implied_vol
        else:
            # Try to compute 30d realized vol from price context
            realized_vol = self._realized_vol_from_context(context)
            if realized_vol is not None:
                vol = realized_vol
            else:
                vol = self._vols.get(asset, DEFAULT_BTC_VOL)
        tte = self._time_to_expiry(metadata)

        if strike <= 0 or spot <= 0:
            return {
                "probability": 0.5,
                "confidence": 0.0,
                "model_type": "crypto_baseline",
                "error": "invalid parameters",
            }

        if tte <= 0:
            # Expired: return intrinsic value
            if contract_type == "price_above":
                intrinsic = 0.99 if spot > strike else 0.01
            elif contract_type == "price_below":
                intrinsic = 0.99 if spot < strike else 0.01
            else:
                intrinsic = 0.5
            return {
                "probability": intrinsic,
                "confidence": 0.0,
                "model_type": "crypto_baseline",
                "asset": asset,
                "spot": spot,
                "strike": strike,
                "expired": True,
            }

        d2 = (math.log(spot / strike) + (self._r - 0.5 * vol**2) * tte) / (vol * math.sqrt(tte))

        if contract_type == "price_above":
            prob = _normal_cdf(d2)
        elif contract_type == "price_below":
            prob = 1.0 - _normal_cdf(d2)
        else:
            prob = 0.5

        prob = max(0.01, min(0.99, prob))
        confidence = max(0.1, min(0.8, 1.0 / (1.0 + tte * 365)))

        return {
            "probability": prob,
            "confidence": confidence,
            "model_type": "crypto_baseline",
            "asset": asset,
            "spot": spot,
            "strike": strike,
            "vol": vol,
            "tte_years": round(tte, 6),
            "d2": round(d2, 4),
        }

    @staticmethod
    def _realized_vol_from_context(context: dict[str, Any]) -> float | None:
        """Compute 30d annualized realized vol from prices in context.

        H4: Detects data interval from timestamps instead of assuming daily.
        Falls back to 365 (crypto default) if no index available.

        Returns None if insufficient data.
        """
        import pandas as pd

        prices = context.get("prices")
        if prices is None or not isinstance(prices, pd.DataFrame):
            return None
        if len(prices) < 31:
            return None
        try:
            close = prices["close"].values[-31:]
            log_returns = np.diff(np.log(close.astype(float)))
            daily_vol = float(np.std(log_returns))
            if daily_vol <= 0:
                return None
            # H4: Detect annualization factor from data interval
            annualization_factor = 365  # default: daily crypto
            if isinstance(prices.index, pd.DatetimeIndex) and len(prices) >= 2:
                median_delta = pd.Series(prices.index[-31:]).diff().dropna().median()
                if median_delta is not None and hasattr(median_delta, "total_seconds"):
                    interval_hours = median_delta.total_seconds() / 3600
                    if interval_hours < 2:  # ~hourly data
                        annualization_factor = 365 * 24
                    elif interval_hours < 12:  # ~4h bars
                        annualization_factor = 365 * 6
                    # else daily (365) is correct
            return daily_vol * math.sqrt(annualization_factor)
        except Exception:
            return None

    def _time_to_expiry(self, metadata: ContractMetadata) -> float:
        """Compute time to expiry in years from metadata."""
        year = metadata.extra.get("expiry_year")
        month = metadata.extra.get("expiry_month")
        day = metadata.extra.get("expiry_day")
        # No hardcoded defaults — missing expiry metadata → treat as expired (audit C-8)
        if year is None or month is None or day is None:
            logger.warning("Missing expiry metadata, treating as expired (tte=0)")
            return 0.0

        try:
            expiry = datetime(year, month, day, 23, 59, 59, tzinfo=UTC)
        except ValueError:
            return 0.0

        now = datetime.now(UTC)
        delta = expiry - now
        days = delta.total_seconds() / 86400.0
        return max(0.0, days / 365.25)

    def options_divergence_edge(
        self,
        metadata: ContractMetadata,
        context: dict[str, Any],
        market_price_cents: int,
        threshold_pct: float = 8.0,
    ) -> dict[str, Any] | None:
        """Compute the standalone options-divergence edge signal.

        Compares options-implied probability against the current Kalshi market
        price.  When the divergence is large enough it provides an independent
        alpha source that is separate from the ML/BS model stacker.

        Args:
            metadata: Parsed contract metadata.
            context: Prediction context dict (may contain ``options_summaries``
                and ``implied_vol``).
            market_price_cents: Current YES market price in cents (1-99).
            threshold_pct: Minimum divergence (percentage points) required for
                ``has_signal`` to be True.  Default: 8.0pp.

        Returns:
            Dict with keys:
                - ``options_prob`` (float): Options-implied probability [0,1].
                - ``divergence_pct`` (float): |options_prob - market_price/100| * 100.
                - ``has_signal`` (bool): Whether divergence >= threshold.
            Returns ``None`` when no options data is available.
        """
        options_prob = self._get_options_implied_prob(metadata, context)
        if options_prob is None:
            return None

        market_prob = market_price_cents / 100.0
        divergence_pct = abs(options_prob - market_prob) * 100.0

        return {
            "options_prob": options_prob,
            "divergence_pct": round(divergence_pct, 2),
            "has_signal": divergence_pct >= threshold_pct,
        }

    def _get_options_implied_prob(
        self,
        metadata: ContractMetadata,
        context: dict[str, Any],
    ) -> float | None:
        """Compute options-implied probability if chain data is available.

        Gracefully returns None when no options data exists, allowing
        the stacker to operate with just ML + BS experts.
        """
        chain_summaries = context.get("options_summaries")
        implied_vol = context.get("implied_vol")

        if chain_summaries is None and implied_vol is None:
            return None

        try:
            from sibyl.domains.crypto.options_implied import OptionsImpliedCalculator

            calc = OptionsImpliedCalculator()
            asset = metadata.extra.get("asset", "BTC")
            spot = self._spot_prices.get(asset, 0.0)  # No BTC fallback for other assets (audit C-7)
            strike = float(metadata.extra.get("strike", 0))
            contract_type = metadata.contract_type

            if strike <= 0 or spot <= 0:
                return None

            # Days to expiry
            tte = self._time_to_expiry(metadata)
            days = max(1, int(tte * 365.25))

            result = calc.implied_prob(
                spot=spot,
                target=strike,
                chain_summaries=chain_summaries,
                iv=implied_vol if isinstance(implied_vol, float) else None,
                days_to_expiry=days,
            )

            if result.n_methods == 0:
                return None

            # Invert for "price_below" contracts
            prob = result.consensus
            if contract_type == "price_below":
                prob = 1.0 - prob

            return prob

        except Exception:
            logger.debug("Options-implied probability failed", exc_info=True)
            return None
