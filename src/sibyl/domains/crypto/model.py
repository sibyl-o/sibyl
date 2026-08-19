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
import os
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.domains.base import ContractMetadata, PredictionModel
from sibyl.domains.crypto.density_v18 import load_v18_density
from sibyl.domains.crypto.feature_history import FeatureHistoryBuffer
from sibyl.learning.calibration import BayesianCalibrationTracker
from sibyl.log_config import log_timing

logger = logging.getLogger(__name__)


class _PAboveUnavailable(Exception):
    """A scalar-bracket boundary's P(S>b) could not be scored (P1a Option B).

    Raised inside the ``_p_above_provider`` closure so ``_coherent_partition_for_event``
    drops the WHOLE event to the per-contract fallback rather than telescoping a
    coherent partition over a poisoned/missing boundary.
    """


@dataclass(frozen=True)
class _ExpertSpec:
    """Descriptor for an optional expert model loaded/run by CryptoPredictionModel.

    Fields:
        name: Human-readable name for logging (e.g. "TFT").
        attr: Instance attribute name on the model (e.g. "_tft_expert").
        subdir: Subdirectory under model_dir to look for artifacts.
        config_file: File inside subdir whose existence triggers loading.
        module_path: Fully-qualified Python module to import from.
        class_name: Class to import and call .load() on.
        load_as_str: Pass str(path) to .load() instead of Path.
        predict_mode: How prediction is invoked in predict_full:
            - "sequence": uses _build_feature_sequence(lookback, ctx)
            - "tabular": uses predict_single(features_dict, feature_names)
            - "ohlcv": uses _ohlcv_sequence from context
            - "bayesian": uses predict_single(features_dict, expert.feature_names)
            - None: not called in predict_full (load-only, e.g. regime detectors)
        result_key: Key in the result dict (e.g. "tft_prob").
        needs_history: Whether to skip prediction if no real history available.
        lookback_via_config: If True, lookback is on expert.config.lookback
            instead of expert.lookback. Only relevant for predict_mode="sequence".
        catch_import_error: If True, catch ImportError during load (optional dep).
        extra_load_kwargs: Additional keyword arguments for special-case loading.
    """

    name: str
    attr: str
    subdir: str
    config_file: str = "config.json"
    module_path: str = ""
    class_name: str = ""
    load_as_str: bool = True
    predict_mode: str | None = None
    result_key: str = ""
    needs_history: bool = False
    lookback_via_config: bool = False
    catch_import_error: bool = True
    extra_load_kwargs: dict[str, Any] = field(default_factory=dict)


# ── Expert registry ──────────────────────────────────────────────
# Each entry fully describes how to load and run one optional expert.
# Order matches the original code for deterministic logging.

_EXPERT_SPECS: list[_ExpertSpec] = [
    # ── Deep-learning sequence experts ──
    _ExpertSpec(
        name="TFT",
        attr="_tft_expert",
        subdir="tft",
        module_path="sibyl.domains.crypto.tft_model",
        class_name="TFTCryptoModel",
        predict_mode="sequence",
        result_key="tft_prob",
        needs_history=True,
    ),
    _ExpertSpec(
        name="ChronosLite",
        attr="_chronos_expert",
        subdir="chronos_lite",
        module_path="sibyl.domains.crypto.chronos_lite",
        class_name="ChronosLiteModel",
        predict_mode="ohlcv",
        result_key="chronos_prob",
    ),
    _ExpertSpec(
        name="PatchTST",
        attr="_patchtst_expert",
        subdir="patch_tst",
        module_path="sibyl.domains.crypto.patch_tst_model",
        class_name="PatchTSTModel",
        predict_mode="sequence",
        result_key="patchtst_prob",
        needs_history=True,
    ),
    _ExpertSpec(
        name="Mamba",
        attr="_mamba_expert",
        subdir="mamba",
        module_path="sibyl.domains.crypto.mamba_model",
        class_name="MambaCryptoModel",
        predict_mode="sequence",
        result_key="mamba_prob",
        needs_history=True,
    ),
    _ExpertSpec(
        name="iTransformer",
        attr="_itransformer_expert",
        subdir="itransformer",
        module_path="sibyl.domains.crypto.itransformer_model",
        class_name="ITransformerModel",
        predict_mode="sequence",
        result_key="itransformer_prob",
        needs_history=True,
    ),
    _ExpertSpec(
        name="KAN",
        attr="_kan_expert",
        subdir="kan",
        module_path="sibyl.domains.crypto.kan_model",
        class_name="KANModel",
        predict_mode="sequence",
        result_key="kan_prob",
        needs_history=True,
    ),
    _ExpertSpec(
        name="WaveNet",
        attr="_wavenet_expert",
        subdir="wavenet",
        module_path="sibyl.domains.crypto.wavenet_model",
        class_name="WaveNetCryptoModel",
        predict_mode="sequence",
        result_key="wavenet_prob",
        needs_history=True,
        lookback_via_config=True,
    ),
    _ExpertSpec(
        name="Diffusion",
        attr="_diffusion_expert",
        subdir="diffusion",
        module_path="sibyl.domains.crypto.diffusion_model",
        class_name="DiffusionForecaster",
        predict_mode="sequence",
        result_key="diffusion_prob",
        needs_history=True,
        lookback_via_config=True,
    ),
    _ExpertSpec(
        name="Transformer-XL",
        attr="_transformer_xl_expert",
        subdir="transformer_xl",
        module_path="sibyl.learning.transformer_expert",
        class_name="TransformerXLExpert",
        predict_mode="sequence",
        result_key="transformer_xl_prob",
        needs_history=True,
        lookback_via_config=True,
    ),
    _ExpertSpec(
        name="FinCast",
        attr="_fincast_expert",
        subdir="fincast",
        module_path="sibyl.domains.crypto.fincast_expert",
        class_name="FinCastExpert",
        predict_mode="sequence",
        result_key="fincast_prob",
        needs_history=True,
        lookback_via_config=True,
    ),
    _ExpertSpec(
        name="GNN",
        attr="_gnn_expert",
        subdir="gnn",
        module_path="sibyl.domains.crypto.gnn_model",
        class_name="GNNCryptoModel",
        predict_mode="sequence",
        result_key="gnn_prob",
        needs_history=True,
        lookback_via_config=True,
    ),
    # ── Tabular experts ──
    _ExpertSpec(
        name="TabPFN",
        attr="_tabpfn_expert",
        subdir="tabpfn",
        module_path="sibyl.learning.tabpfn_expert",
        class_name="TabPFNExpert",
        load_as_str=False,
        predict_mode="tabular",
        result_key="tabpfn_prob",
    ),
    # ── Bayesian expert ──
    _ExpertSpec(
        name="Crypto Bayesian",
        attr="_bayesian_expert",
        subdir="bayesian",
        config_file="posterior.json",
        module_path="sibyl.domains.crypto.bayesian_expert",
        class_name="CryptoBayesianExpert",
        load_as_str=False,
        predict_mode="bayesian",
        result_key="bayesian_prob",
        catch_import_error=False,
    ),
    # ── Regime detectors (load-only, used in _predict_ml) ──
    _ExpertSpec(
        name="CorrelationRegimeDetector",
        attr="_correlation_regime",
        subdir="",
        config_file="correlation_regime.json",
        module_path="sibyl.learning.correlation_regime",
        class_name="CorrelationRegimeDetector",
        load_as_str=False,
    ),
    _ExpertSpec(
        name="HMMRegimeDetector",
        attr="_hmm_detector",
        subdir="",
        config_file="hmm_regime.json",
        module_path="sibyl.learning.hmm_regime",
        class_name="HMMRegimeDetector",
        load_as_str=False,
    ),
    _ExpertSpec(
        name="NeuralRegimeDetector",
        attr="_neural_regime",
        subdir="neural_regime",
        module_path="sibyl.learning.neural_regime",
        class_name="NeuralRegimeDetector",
    ),
]

# Default parameters
# M3: These defaults are used ONLY as Black-Scholes fallback when no live
# price data is available. They were set in Feb 2026 and will become stale.
# The model logs a staleness warning below if they are actually used.
#
# 2026-08-01: they are ALSO now unreachable by anything that produces a
# tradeable probability. Every refusal guard on the spot path tested
# ``spot <= 0`` — and 97,000 passes that — so a missing or unreadable parquet
# priced a REAL tradeable KXBTCD bracket off this constant. The discriminator
# is PROVENANCE (``_spot_live_assets``), not the value: a spot must have
# arrived from ``set_spot_price``, the predict-context sync, or an EXPLICIT
# constructor argument. These module defaults never mark an asset live, so
# they now survive only as a diagnostic display value.
DEFAULT_BTC_PRICE = 97_000.0  # Reasonable BTC price as of Feb 2026
DEFAULT_ETH_PRICE = 2_700.0
DEFAULT_SOL_PRICE = 200.0  # ADR-004 fan-out (added 2026-05-09)
DEFAULT_AVAX_PRICE = 35.0  # ADR-004 fan-out (added 2026-05-09)
DEFAULT_BTC_VOL = 0.65  # Annualized realized vol (~65% for BTC)
DEFAULT_ETH_VOL = 0.75  # ETH slightly more volatile
DEFAULT_SOL_VOL = 0.95  # SOL ~30% more volatile than ETH
DEFAULT_AVAX_VOL = 1.00  # AVAX similar to SOL
MAX_SANE_VOL = 3.0  # 300% annualized; a "fraction" > 3 is percent-scale contamination
DEFAULT_RISK_FREE = 0.045  # ~4.5% risk-free rate
_DEFAULT_PRICES_DATE = "2026-05"  # When these defaults were last calibrated


def _normal_cdf(x: float) -> float:
    """Standard normal CDF using math.erfc.

    M4: Returns 0.5 for NaN/inf inputs to prevent propagation.
    """
    if math.isnan(x) or math.isinf(x):
        return 0.5
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


# B1 stacker gate: re-evaluate at most every 15 minutes so the v17
# cohort crossing the threshold mid-process auto-engages the stacker
# without an operator restart, but the per-cycle predict path doesn't
# pay the tournament-state-file IO cost.
_STACKER_GATE_TTL_S = 900


def _stacker_safe_flag_set() -> bool:
    """True if SIBYL_CRYPTO_STACKER_ENABLED is set to a truthy value."""
    return os.environ.get("SIBYL_CRYPTO_STACKER_ENABLED", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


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
        btc_price: float | None = None,
        eth_price: float | None = None,
        sol_price: float | None = None,
        avax_price: float | None = None,
        btc_vol: float = DEFAULT_BTC_VOL,
        eth_vol: float = DEFAULT_ETH_VOL,
        sol_vol: float = DEFAULT_SOL_VOL,
        avax_vol: float = DEFAULT_AVAX_VOL,
        risk_free_rate: float = DEFAULT_RISK_FREE,
        interval: str = "1d",
    ) -> None:
        self._model_dir = model_dir
        # v18 density (Phase B, flag-gated): swaps the production lognormal
        # p_above for a per-asset Student-t survival function at the
        # price_between/price_above/price_below serve paths. DEFAULT OFF and
        # FAIL-SAFE — this touches the live crypto serve path, so with the
        # flag off (or params.json absent) ``density_source_for`` falls back
        # to EXACTLY ``lognormal_p_above``, byte-identical to today. Allowlist,
        # not a denylist (panel-review fix): a denylist of ("0","false","False")
        # would silently ENABLE v18 on any unrecognized spelling incl. the
        # extremely common all-caps "FALSE" — fail-CLOSED on anything unrecognized.
        self._use_v18_density = os.getenv("SIBYL_CRYPTO_V18_DENSITY", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        # v18 params live in their OWN dir (models/crypto_v18), NOT the serving model_dir
        # (which is crypto_v16b) — the fit + register_crypto_v18 both target crypto_v18.
        # Reading from self._model_dir would silently never find params.json at Phase-C
        # activation. Overridable via SIBYL_CRYPTO_V18_PARAMS_DIR.
        _v18_params_dir = os.getenv("SIBYL_CRYPTO_V18_PARAMS_DIR", "models/crypto_v18")
        self._v18_density = load_v18_density(_v18_params_dir) if self._use_v18_density else None
        # Assets whose spot has been set from a LIVE source (set_spot_price, the
        # predict-context sync, or an EXPLICIT constructor price) — vs the stale
        # hardcoded module defaults. Every spot consumer that produces a
        # tradeable probability requires live provenance (a float-equality check
        # against the defaults would be brittle: a live price can legitimately
        # equal a round default).
        #
        # No production caller passes a ctor price (factory.py, plugin.py,
        # walk_forward_live.py and the scripts all construct with model_dir /
        # interval only), so in production this set is populated exclusively by
        # real spot data; an explicit ctor price is an operator/test assertion
        # of provenance and is honoured as such.
        self._spot_live_assets: set[str] = set()
        self._spot_prices: dict[str, float] = {
            "BTC": DEFAULT_BTC_PRICE,
            "ETH": DEFAULT_ETH_PRICE,
            "SOL": DEFAULT_SOL_PRICE,
            "AVAX": DEFAULT_AVAX_PRICE,
        }
        for _asset_key, _explicit in (
            ("BTC", btc_price),
            ("ETH", eth_price),
            ("SOL", sol_price),
            ("AVAX", avax_price),
        ):
            if _explicit is not None and _explicit > 0:
                self._spot_prices[_asset_key] = float(_explicit)
                self._spot_live_assets.add(_asset_key)
        self._vols = {
            "BTC": btc_vol,
            "ETH": eth_vol,
            "SOL": sol_vol,
            "AVAX": avax_vol,
        }
        self._r = risk_free_rate
        self._interval = interval
        # P1a Option B: per-scan-cycle memo of the coherent scalar-bracket
        # partition, keyed (event_ticker, spot, vol, tte) so every leg of one event
        # reads the IDENTICAL telescoping ladder (the snapshot-consistency invariant).
        # BOUNDED LRU (spot moves each cycle → keys would grow unbounded → OOM in the
        # long-lived daemon); only SUCCESSFUL partitions are cached so a transient
        # failure retries next cycle instead of freezing the event on the fallback.
        self._ladder_cache: OrderedDict[tuple[str, float, float, float], dict[str, Any]] = (
            OrderedDict()
        )
        self._ladder_cache_max = 512
        self._loaded = False
        self._xgb_model: Any = None
        self._feature_names: list[str] = []
        self._extractor: Any = None
        self._platt: dict[str, float] | None = None
        self._beta_cal: Any = None
        self._venn_abers: Any = None
        # roadmap B2: long-lived feature-drift monitor (PSI). Accumulates a
        # buffer of recent prediction features and emits a drift_scale that
        # directional.py uses to de-lever Kelly. None until load() finds a
        # psi_reference.npz; fail-soft (drift_scale defaults to 1.0).
        self._psi_monitor: Any = None
        self._stacker: Any = None
        self._ensemble_models: list[Any] = []
        self._xgb_feature_names: list[str] | None = None
        self._meta_labeler: Any = None
        self._conformal: Any = None
        self._catboost_stacker: Any = None
        self._regime_moe_stacker: Any = None
        self._regime_conformal: Any = None
        # Initialize all expert/regime-detector attributes from the registry.
        # Explicit declarations for attributes used directly in predict_full()
        # (mypy cannot see setattr-based initialization).
        self._correlation_regime: Any = None
        self._hmm_detector: Any = None
        self._neural_regime: Any = None
        for spec in _EXPERT_SPECS:
            setattr(self, spec.attr, None)
        # Set of expert subdir names whose artifacts were absent at load time.
        # Populated by ``load()`` after iterating ``_EXPERT_SPECS``; used by
        # ``predict_full()`` to suppress the noisy "13/14 DL experts failed"
        # WARNING that fired every cycle in production (audit 2026-05-01).
        # Nearly all failures are expected: per the L877 comment, the prod
        # crypto model intentionally ships only XGBoost + calibrators —
        # 0/15 DL experts are trained.
        self._unavailable_experts: set[str] = set()
        self._dx_bridge: Any = None  # Optional DXBridge for regime export to OCaml
        self._target_mode: str = "outcome"  # "outcome", "edge_residual", "edge_class"
        self._feature_mismatch_fatal: bool = False  # Set True in load() if unresolvable
        # Feature accumulator for DL sequence experts. Behavior is
        # byte-identical to the previous bare deque(maxlen=30): the
        # buffer is a thin OOP wrapper that shares its implementation
        # with the v17 cohort shadow runner (Phase 3b).
        self._feature_history: FeatureHistoryBuffer = FeatureHistoryBuffer(maxlen=30)
        self._last_features: dict[str, float] = {}  # Cached for feature health checks
        self.calibration_tracker: BayesianCalibrationTracker | None = None
        # B1 stacker Brier-skill gate cache. Re-evaluated every 15min
        # so the v17 cohort crossing the threshold mid-process auto-
        # engages the stacker without an operator restart.
        self._stacker_gate_decision: Any | None = None
        self._stacker_gate_checked_mono: float | None = None
        # Phase B #22 / audit F3: predict-time drift guard. Populated by
        # ``load()`` via ``read_feature_schema(model_dir)`` — None for legacy
        # model directories that pre-date the per-trainer schema wiring.
        self._feature_schema: Any | None = None
        self._schema_warn_seen: set[str] = set()
        # Serve-time NaN-VALUE observability dedup (companion to the
        # NAME-only ``_schema_warn_seen`` guard): one WARNING per
        # (model_dir, nan-feature-set) fingerprint, DEBUG thereafter.
        self._nan_value_warn_seen: set[str] = set()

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
                            imp_count = (
                                len(self._xgb_feature_names) if self._xgb_feature_names else 0
                            )
                            self._xgb_feature_names = None
                            self._feature_mismatch_fatal = True
                            logger.error(
                                "Feature count mismatch unresolvable: features.json=%d, "
                                "XGBoost=%d, importance=%d — predictions BLOCKED",
                                len(self._feature_names),
                                xgb_n,
                                imp_count,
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

                # roadmap B2: load the PSI drift reference if the trainer wrote
                # one (crypto/trainer._save_psi_reference). Fail-soft — drift
                # monitoring is optional and never blocks prediction.
                psi_path = Path(self._model_dir) / "psi_reference.npz"
                if psi_path.exists():
                    try:
                        from sibyl.monitoring.psi_monitor import FeaturePSIMonitor

                        self._psi_monitor = FeaturePSIMonitor.load_reference(str(psi_path))
                        logger.info("PSI drift reference loaded from %s", psi_path)
                    except Exception:
                        logger.warning("PSI reference load failed (drift disabled)", exc_info=True)
                        self._psi_monitor = None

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

                # Load all optional experts via registry-driven loop
                for spec in _EXPERT_SPECS:
                    self._load_expert(spec)

                # Record which experts had no on-disk artifacts so predict
                # time can suppress the per-cycle "expert failed" warning
                # for these (audit 2026-05-01: was emitting WARNING every
                # cycle for 13/14 expected-empty experts → log noise).
                self._unavailable_experts = {
                    spec.subdir for spec in _EXPERT_SPECS if getattr(self, spec.attr, None) is None
                }
                if self._unavailable_experts:
                    logger.info(
                        "Crypto experts not loaded (no artifacts in %s): %s",
                        self._model_dir,
                        sorted(self._unavailable_experts),
                    )

                logger.info(
                    "Crypto ML model loaded from %s (%d features)",
                    self._model_dir,
                    len(self._feature_names),
                )

                # Load per-model feature_schema.json (predict-time drift guard).
                # Best-effort: missing file → None (legacy models pre-PR #150).
                try:
                    from sibyl.models.feature_schema import read_feature_schema

                    self._feature_schema = read_feature_schema(Path(self._model_dir))
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "read_feature_schema failed for %s",
                        self._model_dir,
                        exc_info=True,
                    )
                    self._feature_schema = None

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

    def _check_stacker_brier_gate(self):
        """Cached Brier-skill gate check (B1).

        Uses an instance-level cache with a 15-minute TTL so the v17
        cohort crossing the threshold mid-process auto-engages the
        stacker without an operator restart, while keeping the per-
        predict cost amortised. Local import keeps the predict path
        light when the safe-flag is off (gate is only consulted in
        the safe-flag-on branch, but caching survives flag toggles).
        """
        from sibyl.domains.crypto.stacker_gate import (
            StackerGateDecision,
            evaluate_stacker_brier_gate,
        )

        mono = time.monotonic()
        cached = self._stacker_gate_decision
        checked_mono = self._stacker_gate_checked_mono
        if (
            cached is not None
            and checked_mono is not None
            and mono - checked_mono < _STACKER_GATE_TTL_S
        ):
            return cached
        try:
            decision = evaluate_stacker_brier_gate()
        except Exception as exc:  # noqa: BLE001 — fail-safe
            logger.warning(
                "stacker brier gate evaluation failed; treating as gate hold: %s",
                exc,
            )
            decision = StackerGateDecision(
                passed=False,
                reason="gate_error",
                detail={"error": str(exc)},
            )
        self._stacker_gate_decision = decision
        self._stacker_gate_checked_mono = mono
        return decision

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
        self._stacker_gate_decision = None
        self._stacker_gate_checked_mono = None
        for spec in _EXPERT_SPECS:
            setattr(self, spec.attr, None)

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
            raise ValueError(f"set_spot_price: price must be > 0, got {price} for {asset}")
        self._spot_prices[asset.upper()] = price
        self._spot_live_assets.add(asset.upper())

    def _live_spot(self, asset: str) -> float | None:
        """Spot for ``asset`` ONLY if it came from a live source; else None.

        The single chokepoint for the spot-provenance rule. ``_spot_prices``
        always holds SOMETHING (the module defaults), and that something passes
        every ``spot <= 0`` guard, so "is there a spot?" is the wrong question —
        "is this spot real?" is the right one. Callers that produce a tradeable
        probability MUST abstain on None; the coherent-ladder branch has done
        exactly this since the 2026-07-14 panel review, and this generalises it
        to the four other consumers (`_predict_between`, `_predict_baseline`,
        `_get_options_implied_full`, and the `_predict_ml` provenance stamp).
        """
        key = asset.upper()
        if key not in self._spot_live_assets:
            return None
        spot = self._spot_prices.get(key, 0.0)
        return float(spot) if spot > 0 else None

    def set_volatility(self, asset: str, vol: float) -> None:
        """Update the volatility for an asset.

        Raises:
            ValueError: If vol is NaN, negative, or zero. (Mirrors
            ``set_spot_price``; vol<=0 would otherwise ZeroDivisionError in the
            BS baseline's ``d2`` denominator and silently return a constant band
            prob in ``_predict_between``.)
        """
        if not isinstance(vol, (int, float)) or math.isnan(vol) or vol <= 0:
            raise ValueError(f"set_volatility: vol must be > 0, got {vol} for {asset}")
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
        seq = self._feature_history.build_sequence(
            feature_names=self._feature_names,
            lookback=lookback,
        )
        if seq is not None:
            return seq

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

    def _load_expert(self, spec: _ExpertSpec) -> None:
        """Load a single optional expert from its on-disk artifacts.

        Sets ``self.<spec.attr>`` to the loaded expert or None.
        """
        import importlib

        base = Path(self._model_dir)
        if spec.subdir:
            artifact_dir = base / spec.subdir
            config_path = artifact_dir / spec.config_file
        else:
            # Flat file directly under model_dir (e.g. hmm_regime.json)
            config_path = base / spec.config_file
            artifact_dir = base

        if not config_path.exists():
            setattr(self, spec.attr, None)
            return

        try:
            mod = importlib.import_module(spec.module_path)
            cls = getattr(mod, spec.class_name)
            load_arg: str | Path = str(artifact_dir) if spec.load_as_str else artifact_dir
            # Flat-file experts (no subdir) load from the config file path itself
            if not spec.subdir:
                load_arg = str(config_path) if spec.load_as_str else config_path
            expert = cls.load(load_arg)
            setattr(self, spec.attr, expert)
            logger.info("%s expert loaded from %s", spec.name, artifact_dir)
        except ImportError:
            if spec.catch_import_error:
                logger.debug(
                    "Optional dependency missing, skipping %s expert",
                    spec.name,
                )
            else:
                logger.warning("%s expert load failed (import)", spec.name, exc_info=True)
            setattr(self, spec.attr, None)
        except Exception:
            logger.warning("%s expert load failed", spec.name, exc_info=True)
            setattr(self, spec.attr, None)

    def _run_expert(
        self,
        spec: _ExpertSpec,
        result: dict[str, Any],
        seq_ctx: dict[str, Any],
        has_real_history: bool,
        context: dict[str, Any],
    ) -> float | None:
        """Run a single expert prediction and store it in ``result``.

        Returns the probability or None if the expert was skipped/failed.
        """
        expert = getattr(self, spec.attr, None)
        if expert is None or not expert.is_fitted:
            return None
        if spec.needs_history and not has_real_history:
            return None

        try:
            prob: float | None = None
            if spec.predict_mode == "sequence":
                lookback = expert.config.lookback if spec.lookback_via_config else expert.lookback
                feature_seq = self._build_feature_sequence(lookback, seq_ctx)
                prob = expert.predict_single(feature_seq)
            elif spec.predict_mode == "tabular":
                prob = expert.predict_single(
                    result.get("_features", {}),
                    self._feature_names,
                )
            elif spec.predict_mode == "ohlcv":
                ohlcv_seq = context.get("_ohlcv_sequence")
                if ohlcv_seq is None:
                    logger.debug(
                        "No _ohlcv_sequence in context, skipping %s",
                        spec.name,
                    )
                    return None
                prob = expert.predict_single(ohlcv_seq)
            elif spec.predict_mode == "bayesian":
                prob = expert.predict_single(
                    result.get("_features", {}),
                    expert.feature_names,
                )

            if prob is not None:
                result[spec.result_key] = prob
            return prob
        except Exception:
            logger.debug("%s prediction failed", spec.name, exc_info=True)
            return None

    def _raw_p_above(
        self,
        *,
        strike: float,
        base_metadata: ContractMetadata,
        context: dict[str, Any],
    ) -> float | None:
        """The model's OWN P(S > strike) at an arbitrary boundary (P1a Option B).

        Audited PURE (2026-07-13): crypto_v16b consumes ZERO per-contract-live-state
        features — only moneyness / norm_distance / tte_days vary with the strike,
        and the extractor reads ``current_price`` from the context's prices df (NOT
        the contract). So synthesizing a ``price_above`` contract at ``strike`` and
        running the UNCHANGED ``_predict_ml`` path sweeps exactly the 3 strike
        features and holds the other ~50 event-constant — byte-identical to how the
        trainer built each row (it varies only strike per timestamp). For a
        ``price_above`` contract ``_predict_ml`` returns P(S>strike) directly (no
        NO-side flip). Returns ``None`` on failure (caller falls back). Note:
        strikes beyond ±15% of spot are extrapolation — XGBoost saturates flat and
        the downstream PAVA still guarantees monotonicity, so far-tail values are
        low-confidence, not catastrophic.
        """
        try:
            extra = dict(base_metadata.extra)
            extra["strike"] = float(strike)
            synth = ContractMetadata(
                domain="crypto",
                contract_type="price_above",
                raw_id=f"_pabove_{extra.get('asset', 'BTC')}_{strike:g}",
                extra=extra,
            )
            result = self._predict_ml(synth, **context)
        except Exception:  # noqa: BLE001 — never block; caller falls back
            logger.debug("crypto _raw_p_above failed at strike %s", strike, exc_info=True)
            return None
        if result is None:
            return None
        prob = result.get("probability")
        if prob is None:
            return None
        prob = float(prob)
        # NaN would slip through the clip (NaN < 0 is False) into a NaN partition
        # AND make an unretrievable NaN cache key — treat it as a scoring failure.
        return None if math.isnan(prob) else prob

    def _p_above_provider(
        self,
        *,
        base_metadata: ContractMetadata,
        context: dict[str, Any],
    ) -> Callable[[float], float]:
        """A memoized ``p_above(b) -> P(S > b)`` over ONE (spot,vol,tte) snapshot.

        Closes over ``context`` (the event's shared feature state) so every boundary
        of the event is scored on the identical snapshot — the load-bearing
        telescoping invariant. Output clipped to ``[0, 1]`` BEFORE the downstream
        PAVA (which assumes bounded input); a failed boundary raises
        ``_PAboveUnavailable`` so ``_coherent_partition_for_event`` drops the whole
        event to fallback rather than telescoping over a poisoned ladder.
        """
        cache: dict[float, float] = {}

        def p_above(b: float) -> float:
            hit = cache.get(b)
            if hit is not None:
                return hit
            raw = self._raw_p_above(strike=b, base_metadata=base_metadata, context=context)
            if raw is None:
                raise _PAboveUnavailable(b)
            v = 0.0 if raw < 0.0 else (1.0 if raw > 1.0 else raw)
            cache[b] = v
            return v

        return p_above

    def _coherent_partition_for_event(
        self,
        *,
        event_ticker: str,
        spot: float,
        vol: float,
        tte: float,
        base_metadata: ContractMetadata,
        context: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Coherent per-ticker partition over one event's RECORDED ladder.

        Memoized on ``(event_ticker, spot, vol, tte)`` so every leg of the event in
        one scan cycle reads the IDENTICAL telescoping partition. Returns
        ``{"probs": {ticker: P(YES)}, "prob_sum", "n_violations", "boundaries"}`` or
        ``None`` (caller falls back to the per-contract path). Fail-soft: any error
        drops the whole event.

        p_above source — LOGNORMAL, not the XGB sweep (2026-07-14 revision of P1a
        Option B): live rows proved the ``_raw_p_above`` XGB sweep is FLAT in the
        boundary (~0.17-0.18 across a 46%-of-spot range, both assets — its own
        docstring's "XGBoost saturates flat" beyond ±15%, but observed at ALL
        boundaries), and PAVA telescopes a flat CDF into a coherent-sum but
        DEGENERATE partition (~0.82 in a bottom tail the market prices at 1¢,
        near-money brackets at the clamp floor vs market 70¢ — event
        KXETH-26JUL1418, panel-confirmed 6/6). ``lognormal_p_above`` is monotone and
        strike-sensitive by construction (zero isotonic corrections), matching the
        `_predict_between` baseline, so tails and betweens finally come from ONE
        distribution. The XGB sweep (``_raw_p_above``/``_p_above_provider``) is
        benched, not deleted — it becomes viable again only after a retrain that
        makes P(S>K) genuinely boundary-sensitive.
        """
        key = (event_ticker, round(spot, 2), round(vol, 6), round(tte, 6))
        cached = self._ladder_cache.get(key)
        if cached is not None:
            self._ladder_cache.move_to_end(key)  # LRU touch
            return cached
        result: dict[str, Any] | None = None
        try:
            from sibyl.domains.crypto.bracket_scan import scanned_event_ladder
            from sibyl.domains.crypto.density_v18 import density_source_for
            from sibyl.domains.crypto.event_ladder import band_probabilities

            markets = scanned_event_ladder(event_ticker)
            if len(markets) >= 2:
                asset = str(base_metadata.extra.get("asset", "")).upper()
                p_above = density_source_for(
                    asset, spot=spot, vol=vol, tte=tte, v18=self._v18_density
                )
                ladder = band_probabilities(markets, p_above)
                result = {
                    "probs": ladder.probs,
                    "prob_sum": ladder.prob_sum,
                    "n_violations": ladder.n_violations,
                    "boundaries": ladder.boundaries,
                    "band_prob_method": (
                        "studentt_ladder"
                        if self._v18_density and asset in self._v18_density
                        else "lognormal_ladder"
                    ),
                }
        except _PAboveUnavailable:
            logger.debug("crypto coherent partition unavailable for %s", event_ticker)
        except Exception:  # noqa: BLE001 — never block; caller falls back
            logger.debug("crypto coherent partition failed for %s", event_ticker, exc_info=True)
        # Cache SUCCESS only (a transient failure retries next cycle, never freezes);
        # bounded LRU so the daemon can't grow it without limit as spot moves.
        if result is not None:
            self._ladder_cache[key] = result
            if len(self._ladder_cache) > self._ladder_cache_max:
                self._ladder_cache.popitem(last=False)  # evict oldest
        return result

    def latest_partition(self, event_ticker: str) -> dict[str, float] | None:
        """The freshest cached coherent partition ``{ticker: P(YES)}`` for an event.

        Reads ``self._ladder_cache`` (populated by ``_coherent_partition_for_event``
        when any leg of the event was scored this cycle) and returns the ``probs``
        dict for ALL brackets of the freshest snapshot — the record-only full-ladder
        pass writes exactly these. ``None`` when the event was not scored this cycle
        (cold memo) — the caller records nothing (never force-computes).

        Freshest = last-touched matching key. ``_ladder_cache`` is ACCESS-ordered
        (LRU: ``_coherent_partition_for_event`` ``move_to_end``\\s every cache HIT and
        appends every new success), so the most-recently-used entry is last. That is
        the correct "freshest" basis: an exact key match on a hit means the touched
        entry's cached probs ARE valid for the (spot, vol, tte) state that touched it,
        so "last-touched" coincides with "freshest / correct-basis" (no stale-snapshot
        return → no mixed-basis partition).
        """
        latest: dict[str, float] | None = None
        for key, val in self._ladder_cache.items():  # access order (LRU) → last match is freshest
            if key[0] == event_ticker and val is not None:
                latest = val.get("probs")
        return latest

    def predict_full(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> dict[str, Any]:
        if not self._loaded:
            self.load()

        # Sync spot price from prediction context (overrides hardcoded default)
        spot_price = context.get("spot_price")
        if spot_price is not None and spot_price > 0:
            # Uppercase at the SYNC site: `set_spot_price` and every downstream
            # provenance read normalize, so stamping under a raw (possibly
            # lowercase) metadata asset would register a live spot the guards
            # can never see — silently re-opening the default-spot path.
            asset = str(metadata.extra.get("asset", "BTC")).upper()
            self._spot_prices[asset] = spot_price
            self._spot_live_assets.add(asset)
        else:
            # M3: Warn if using hardcoded default prices (stale since _DEFAULT_PRICES_DATE)
            asset = str(metadata.extra.get("asset", "BTC")).upper()
            if self._spot_prices.get(asset) in (DEFAULT_BTC_PRICE, DEFAULT_ETH_PRICE):
                logger.warning(
                    "Using hardcoded default price for %s ($%.0f from %s) — "
                    "live price data unavailable, BS baseline may be stale",
                    asset,
                    self._spot_prices[asset],
                    _DEFAULT_PRICES_DATE,
                )

        # P1a Option B (2026-07-13): EVENT-AWARE coherent partition. Score the
        # whole event's recorded ladder ONCE through the model's own P(S>b) +
        # event_ladder.band_probabilities (PAVA isotonic → telescopes to ~1), so
        # the per-bracket P(YES) form a valid partition the Σp firewall admits —
        # instead of the incoherent per-contract split (lognormal `between` +
        # discriminative `tail`, Σp≈1.55). Applies to ANY scalar-bracket leg whose
        # event is in the scan cache with a complete bounded ladder; anything else
        # (un-scanned, gapped >cap ladder, missing tail) falls through UNCHANGED and
        # is honestly dropped by the firewall (P1b covers those). Fail-soft.
        if metadata.contract_type in ("price_between", "price_above", "price_below"):
            # Whole branch guarded: scalar_bracket_event_id / _time_to_expiry /
            # extra/context access could raise, and this runs on the paper trade
            # path — an escape here would break production. Any failure falls soft
            # to the per-contract path below.
            try:
                from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

                _event = scalar_bracket_event_id(contract_id)
                _asset = str(metadata.extra.get("asset", "BTC")).upper()
                _spot = self._live_spot(_asset) or 0.0
                # Spot-freshness guard (panel 2026-07-14): the partition is now a
                # lognormal ladder centred on spot, so a coherent ladder built on the
                # hardcoded-default (stale) spot would be coherently WRONG — worse
                # than absent. PROVENANCE-based (was float-equality vs the defaults —
                # brittle, a live price can equal a round default): the asset must
                # have received a live spot at least once. Fall through to the
                # per-contract path otherwise (whose rows the Σp firewall then
                # honestly drops from scoring).
                _spot_is_live = _asset in self._spot_live_assets
                if _event and _spot > 0 and _spot_is_live:
                    # Robust vol: `context.get() or ...` would swallow a legit 0.0
                    # AND let a NaN through (NaN is truthy). Take the context vol
                    # only when it's a finite positive number, else the asset default.
                    _raw_vol = context.get("implied_vol") if isinstance(context, dict) else None
                    _vol = (
                        float(_raw_vol)
                        if isinstance(_raw_vol, (int, float)) and _raw_vol > 0
                        else self._vols.get(_asset, DEFAULT_BTC_VOL)
                    )
                    _tte = self._time_to_expiry(metadata)
                    _partition = self._coherent_partition_for_event(
                        event_ticker=_event,
                        spot=_spot,
                        vol=float(_vol),
                        tte=_tte,
                        base_metadata=metadata,
                        context=context,
                    )
                    if _partition is not None and contract_id in _partition["probs"]:
                        _p = _partition["probs"][contract_id]
                        _p = 1e-6 if _p < 1e-6 else (1.0 - 1e-6 if _p > 1.0 - 1e-6 else _p)
                        return {
                            "probability": _p,
                            # Same tte-scaled convention as _predict_between (one
                            # confidence scheme for BS-derived probabilities). The old
                            # n_violations-based formula degenerates to a flat 1.0
                            # under a monotone lognormal p_above (zero corrections).
                            "confidence": max(0.1, min(0.8, 1.0 / (1.0 + _tte * 365))),
                            "model_type": "crypto_coherent_ladder",
                            "band_prob_method": _partition.get(
                                "band_prob_method", "lognormal_ladder"
                            ),
                            "asset": _asset,
                            "spot": _spot,
                            "coherent_prob_sum": round(_partition["prob_sum"], 4),
                            "coherent_n_violations": _partition["n_violations"],
                        }
            except Exception:  # noqa: BLE001 — fail-soft; never break the trade path
                logger.debug(
                    "crypto coherent-partition branch failed for %s", contract_id, exc_info=True
                )
            # fall through (fail-soft): un-scanned / incomplete event → per-contract.

        # Scalar-bracket (between) contracts answer P(floor <= S <= cap), NOT a
        # single threshold. The XGBoost / options-implied / stacker machinery
        # below all predict P(S > K); routing a between bracket through them
        # answers the WRONG question (the crypto bracket mis-spec). Compute a
        # coherent band probability from the BS lognormal survival function and
        # return early. Genuine tails (greater/less, contract_type price_above/
        # price_below) keep the existing P(S>K) path — already correct.
        if metadata.contract_type == "price_between":
            return self._predict_between(metadata, **context)

        # ML path: use XGBoost if model loaded and price data available
        if self._xgb_model is not None:
            result = self._predict_ml(metadata, **context)
            if result is not None:
                # Combine experts: CatBoost meta-stacker > Dirichlet stacker
                bs_result = self._predict_baseline(metadata, **context)
                ml_prob = result["probability"]
                # A REFUSED baseline (no live spot, insane vol, invalid params)
                # returns the placeholder 0.5 — passing that on as `bs_prob`
                # launders a refusal into a confident-looking expert vote the
                # stacker weights like any other. None instead; the downstream
                # `if bs_prob is not None` guards already handle it.
                bs_refused = bs_result.get("should_trade") is False
                bs_prob = None if bs_refused else bs_result["probability"]

                # Add options-implied expert if chain data is available
                # Determine upfront whether options chain data was provided —
                # this is the same check _get_options_implied_full uses at its
                # entry point (line 2224). When no chain data is present
                # (backtest, no-IV context) the expert is "not applicable",
                # not "failed"; seeding it as None would make it an unexpected
                # failure (it is not in _unavailable_experts, which is populated
                # from _EXPERT_SPECS — artifact-backed experts — at load time)
                # and trip the expert-failure quality gate on every cycle.
                _options_chain_in_context = (
                    context.get("options_summaries") is not None
                    or context.get("implied_vol") is not None
                )
                options_full = self._get_options_implied_full(
                    metadata,
                    context,
                )
                options_prob: float | None = None
                if options_full is not None:
                    options_prob = options_full["consensus"]
                    result["options_implied_prob"] = options_prob
                    # Divergence vs ML prob (for signal metadata and standalone signal)
                    result["options_divergence_pct"] = round(
                        abs(options_prob - ml_prob) * 100,
                        2,
                    )
                    # Store per-method probabilities in result for downstream consumers
                    _opts_feature_keys = (
                        "options_prob_zscore",
                        "options_prob_touch",
                        "options_prob_baw",
                        "options_prob_vertical",
                        "options_prob_disagreement",
                        "options_prob_mean",
                    )
                    for key in _opts_feature_keys:
                        result[key] = options_full.get(key)
                    # NOTE: Do NOT inject into _features dict — these features
                    # are not in the training feature set (features.json) and
                    # would create a train/inference schema mismatch. They live
                    # in the result dict as metadata only. They'll become XGBoost
                    # inputs after a retrain that includes them.

                # Prepare context dict for _build_feature_sequence
                _seq_ctx: dict[str, Any] = dict(context)
                _seq_ctx["_current_features"] = result.get("_features", {})
                # H1: Check if we have real history or will cold-start tile
                _has_real_history = (
                    len(self._feature_history) > 0 or context.get("_feature_sequence") is not None
                )

                # Run all experts via registry-driven loop.
                # "options" is only included when chain data was present in
                # context: no data → expert is not applicable (omit entirely);
                # data present but calculation returned None → unexpected failure
                # (include as None so it lands in _unexpected_failed below).
                _expert_results: dict[str, float | None] = (
                    {"options": options_prob} if _options_chain_in_context else {}
                )
                for spec in _EXPERT_SPECS:
                    if spec.predict_mode is not None:
                        prob = self._run_expert(
                            spec,
                            result,
                            _seq_ctx,
                            _has_real_history,
                            context,
                        )
                        # Use subdir as the summary key (matches original keys)
                        _expert_results[spec.subdir] = prob

                _active = [k for k, v in _expert_results.items() if v is not None]
                _failed = [k for k, v in _expert_results.items() if v is None]
                # Partition into "expected" (artifact missing at load time —
                # known-empty in this model dir) vs "unexpected" (loaded
                # but predict_single returned None — actionable). Only WARN
                # on the unexpected set so the log isn't flooded by the
                # known 13/14 prod state ("0/15 DL experts trained" — see
                # comment at L885 below).
                _unexpected_failed = [k for k in _failed if k not in self._unavailable_experts]
                if _unexpected_failed:
                    logger.warning(
                        "%d/%d crypto experts unexpectedly failed for %s: %s",
                        len(_unexpected_failed),
                        len(_expert_results),
                        contract_id,
                        ", ".join(_unexpected_failed),
                    )
                result["expert_failures"] = len(_failed)
                result["expert_failures_unexpected"] = len(_unexpected_failed)
                result["active_experts"] = _active

                # ── Stacker safe-flag + Brier-skill gate (B1) ──────────
                # By default the stacker is DISABLED because it was trained
                # on 16 expert inputs but in production only receives {ml,
                # bs} (0/15 DL experts are trained). With 2 inputs the
                # weights re-normalize but the calibration drifts — false
                # confidence in either direction.
                #
                # SIBYL_CRYPTO_STACKER_ENABLED=1 turns the safe-flag on.
                # The Brier-skill gate (B1, src/sibyl/domains/crypto/
                # stacker_gate.py) then checks the v17 cohort tournament:
                # the stacker only engages if at least one cohort member
                # has earned positive Brier-skill on ≥30 settlements
                # vs the v16b baseline. This auto-activates the moment
                # the cohort soak crosses the threshold — no operator
                # restart needed. Cache TTL 15min.
                #
                # SIBYL_CRYPTO_STACKER_BYPASS_GATE=1 is the operator
                # escape hatch for experiments where you know the
                # calibration mismatch is acceptable.
                result["ml_prob"] = ml_prob
                result["bs_prob"] = bs_prob
                gate_decision = self._check_stacker_brier_gate()
                stacker_flag = _stacker_safe_flag_set()
                if stacker_flag and self._stacker is not None and gate_decision.passed:
                    # Build the expert→prob dict the stacker expects. Drop
                    # None entries (the stacker filters by membership but
                    # explicit drop keeps the log line accurate). Add the
                    # always-present ml + bs probs as expert votes.
                    _stacker_inputs: dict[str, float] = {
                        k: v for k, v in _expert_results.items() if isinstance(v, (int, float))
                    }
                    _stacker_inputs.setdefault("ml", float(ml_prob))
                    if bs_prob is not None:
                        _stacker_inputs.setdefault("bs", float(bs_prob))
                    try:
                        combined = self._stacker.combine(_stacker_inputs, contract_id)
                        result["probability"] = float(combined)
                        result["stacker_disabled"] = False
                        result["stacker_combined_prob"] = float(combined)
                        result["stacker_n_inputs"] = len(_stacker_inputs)
                        logger.info(
                            "crypto stacker engaged for %s: n_inputs=%d combined=%.4f "
                            "(raw_ml=%.4f, bs=%s)",
                            contract_id,
                            len(_stacker_inputs),
                            combined,
                            ml_prob,
                            f"{bs_prob:.4f}" if bs_prob is not None else "None",
                        )
                    except Exception:  # noqa: BLE001 — safe-flag must never crash predict
                        logger.warning(
                            "crypto stacker.combine failed for %s; falling back to raw ml_prob",
                            contract_id,
                            exc_info=True,
                        )
                        result["stacker_disabled"] = True
                        result["stacker_disabled_reason"] = "combine_error"
                        result["stacker_error"] = True
                else:
                    result["stacker_disabled"] = True
                    if not stacker_flag:
                        result["stacker_disabled_reason"] = "flag_off"
                    elif self._stacker is None:
                        result["stacker_disabled_reason"] = "no_artifact"
                    else:
                        result["stacker_disabled_reason"] = gate_decision.reason
                        result["stacker_gate_detail"] = gate_decision.detail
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

    def _warn_nan_feature_values(self, X: np.ndarray, feature_names: list[str]) -> None:
        """Log NaN VALUES among trained features (serve-time observability).

        The predict-time feature_schema drift guard checks feature NAMES
        only, so a trained feature whose input slice never reaches the
        prediction context is present-but-NaN and invisible to it (the
        defi_data gap left 4 features silently NaN for v16b's entire
        production life). This companion counts NaN values in the
        assembled feature vector each prediction and logs at WARNING once
        per (model_dir, nan-feature-set) fingerprint, then DEBUG —
        mirroring the ``_schema_warn_seen`` dedup. Observability only:
        never raises, never blocks prediction.
        """
        try:
            nan_idx = np.where(np.isnan(X[0]))[0]
            if len(nan_idx) == 0:
                return
            nan_names = sorted(str(feature_names[i]) for i in nan_idx)
            fingerprint = f"{self._model_dir}:{','.join(nan_names)}"
            first_time = fingerprint not in self._nan_value_warn_seen
            self._nan_value_warn_seen.add(fingerprint)
            log_fn = logger.warning if first_time else logger.debug
            log_fn(
                "NaN feature values at predict time in crypto model %s: "
                "%d/%d trained features NaN: %s",
                self._model_dir,
                len(nan_names),
                len(feature_names),
                nan_names,
            )
        except Exception:
            logger.debug("nan-feature-value observability failed", exc_info=True)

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

        # Export regime state to OCaml DX via IPC bridge.
        # HMMRegimeDetector emits hmm_regime/hmm_bull_prob/hmm_bear_prob with
        # 0=bear..2=bull; OCaml's regime router uses the mirror convention, so
        # the direction is remapped at the boundary. Reading the legacy
        # regime/bull_prob keys previously made this always export Neutral.
        if hmm_regime is not None and self._dx_bridge is not None:
            try:
                from sibyl.ipc.bridge import hmm_regime_to_ocaml_direction

                def _finite(key: str, default: float) -> float:
                    try:
                        v = float(hmm_regime.get(key))  # type: ignore[arg-type]
                    except (TypeError, ValueError):
                        return default
                    return default if v != v else v  # NaN → default

                direction = hmm_regime_to_ocaml_direction(hmm_regime.get("hmm_regime"))
                bull_p = _finite("hmm_bull_prob", 0.333)
                bear_p = _finite("hmm_bear_prob", 0.333)
                # OCaml RegimeIPC.direction_probs = (P(bull), P(neutral), P(bear)).
                neutral_p = max(0.0, 1.0 - bull_p - bear_p)
                self._dx_bridge.write_regime(
                    direction=direction,
                    probs=[bull_p, neutral_p, bear_p],
                    realized_vol=_finite("realized_vol", 0.0),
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
                news_sentiment=context.get("news_sentiment"),
                llm_signals=context.get("llm_signals"),
                cross_domain_econ=context.get("cross_domain_econ"),
                kol_signals=context.get("kol_signals"),
                # kalshi_market has NO live-path producer (audit 2026-07-03,
                # S5b): nothing on the paper/production path sets it, so the
                # kalshi_* family (incl. kalshi_book_imbalance) is NaN by
                # construction. Wiring it needs the Kalshi client's market
                # quote/orderbook at signal time — exchange-side plumbing, a
                # network call on the prediction path, deliberately NOT added
                # here. Left NaN (honest) rather than fabricated.
                kalshi_market=context.get("kalshi_market"),
                fitted_surface=context.get("fitted_vol_surface"),
                # S5b: latest captured Bybit book for the contract's asset
                # (plugin's lob_books slice; absent/stale → None → NaN family).
                lob_orderbook=(context.get("lob_books") or {}).get(
                    str(metadata.extra.get("asset", "BTC"))
                ),
            )

        # Phase B #22 / audit F3: predict-time feature_schema drift guard.
        # Soft-fail (warn, continue) — schema validation is observability,
        # not a fill-blocker. De-duped per (mismatch-fingerprint) so a
        # persistent drift logs once per (model_dir, missing-key-set).
        if self._feature_schema is not None and features:
            from sibyl.models.feature_schema import FeatureSchemaError

            try:
                self._feature_schema.validate(features, allow_unknown=True)
            except FeatureSchemaError as exc:
                fingerprint = str(exc)
                if fingerprint not in self._schema_warn_seen:
                    self._schema_warn_seen.add(fingerprint)
                    logger.warning(
                        "feature_schema drift in crypto model %s: %s",
                        self._model_dir,
                        exc,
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

        # Serve-time NaN-VALUE observability: the feature_schema guard
        # above validates NAMES only — a trained feature can be
        # present-but-NaN (e.g. the defi_data slice missing from the
        # prediction context left 5/53 v16b features silently NaN,
        # audit 2026-07-01) without tripping it. Never blocks prediction.
        self._warn_nan_feature_values(X, xgb_cols)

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

        asset = str(metadata.extra.get("asset", "BTC")).upper()
        # NOT gated on liveness: the ML probability comes from the extracted
        # feature vector (built off the `prices` frame in context), never from
        # `_spot_prices`, so refusing here would abstain on a path the default
        # spot does not actually feed. It IS stamped with its provenance so the
        # recorded `spot` can't be mistaken for a live quote downstream.
        spot_live = self._live_spot(asset)
        spot = spot_live if spot_live is not None else self._spot_prices.get(asset, 0.0)
        tte = self._time_to_expiry(metadata)

        # roadmap B2: feed this prediction's features into the drift monitor and
        # emit a drift_scale (>= 1.0) that directional.py uses to de-lever Kelly
        # under feature drift. Fail-soft: cold buffer / no monitor → 1.0 (no-op).
        drift_scale = 1.0
        if self._psi_monitor is not None and features:
            try:
                from sibyl.monitoring.drift_scale import drift_scale_from_psi

                drift_scale = drift_scale_from_psi(self._psi_monitor.check(features))
            except Exception:
                logger.debug("drift_scale computation failed (defaulting to 1.0)", exc_info=True)
                drift_scale = 1.0

        result = {
            "probability": prob,
            "confidence": confidence,
            "prob_lower": prob_lower,
            "prob_upper": prob_upper,
            "drift_scale": drift_scale,
            "conformal_lower": conformal_lower,
            "conformal_upper": conformal_upper,
            "model_type": "crypto_ml",
            "asset": asset,
            "strike": metadata.extra.get("strike", 0),
            "spot": spot,
            "spot_is_live": spot_live is not None,
            "tte_years": round(tte, 6),
            "vol": self._vols.get(asset, DEFAULT_BTC_VOL),
            "top_features": top_features,
            "n_features": len(self._feature_names),
            "_features": features,  # private: used by TabPFN in predict_full + health checks
            # `_model_feature_names` (Stream D1, 2026-05-27): tuple of
            # the features the loaded model was actually trained on. The
            # PredictionQualityGate restricts its feature_nan_ratio
            # denominator to this set when present — previously the gate
            # counted NaN against every feature the extractor declared
            # (217 today), inflating the ratio above the 30% threshold
            # even when the model's own 65-feature input slice was 8% NaN.
            "_model_feature_names": tuple(self._feature_names),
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
        asset = str(metadata.extra.get("asset", "BTC")).upper()
        strike = metadata.extra.get("strike", 0)
        contract_type = metadata.contract_type

        # Spot PROVENANCE gate (2026-08-01), not just `spot > 0`. d2 is computed
        # from log(spot/strike), so a hardcoded-default spot yields a confident,
        # completely fictional digital price. This baseline is only "diagnostic"
        # when predict_full reaches it via the ML-unavailable fall-through — it
        # is also the `bs` expert vote fed to the stacker, so it must refuse.
        spot_live = self._live_spot(asset)  # No BTC fallback for other assets (audit C-7)
        if spot_live is None:
            return {
                "probability": 0.5,
                "confidence": 0.0,
                "model_type": "crypto_baseline",
                "should_trade": False,
                "asset": asset,
                "error": "no live spot (refusing the hardcoded default)",
            }
        spot = spot_live

        # Vol priority: live IV > 30d realized vol from prices > hardcoded default
        implied_vol = context.get("implied_vol")
        if implied_vol is not None and 0 < implied_vol <= MAX_SANE_VOL:
            vol = implied_vol
        else:
            # Try to compute 30d realized vol from price context (also covers
            # an absurd percent-scale implied_vol falling through here)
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
            # Expired: return intrinsic value (vol is irrelevant here, so
            # resolve before the sanity check below)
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

        if vol > MAX_SANE_VOL:
            # Defensive: even the realized/default fallback came back insane
            # (should not happen, but refuse rather than emit a 0.01-clamped
            # degenerate band from a percent-scale-contaminated sigma).
            return {
                "probability": 0.5,
                "confidence": 0.0,
                "model_type": "crypto_baseline",
                "should_trade": False,
                "error": "insane vol (percent-scale contamination?)",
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

    def _predict_between(self, metadata: ContractMetadata, **context: Any) -> dict[str, Any]:
        """Coherent band probability for a scalar-bracket (between) contract.

        P(floor <= S_T <= cap) via the Black-Scholes lognormal digital spread
        ``N(d2_floor) - N(d2_cap)`` — i.e. ``event_ladder.band_probability_single``
        with a lognormal ``p_above`` (monotone, so coherent by construction;
        never negative). This is the principled estimate for a between bracket;
        the XGBoost model only knows P(S>K) and cannot express a band coherently
        from a single call (adversarial-review blocker).

        The single-threshold beta/Platt calibrators and the calibration tracker
        are deliberately NOT applied: they were fitted on P(S>K) outcomes and are
        invalid for a band probability (``cal(a)-cal(b) != cal(a-b)``). Vol
        priority mirrors ``_predict_baseline`` (live IV > realized > default).
        """
        from sibyl.domains.crypto.density_v18 import density_source_for
        from sibyl.domains.crypto.event_ladder import band_probability_single

        # Uppercase at source (mirrors the coherent path) so the v18 density routing AND
        # the band_prob_method provenance below read the same asset key (params keys are
        # uppercase); the parser already normalizes, so this is a no-op safety net.
        asset = str(metadata.extra.get("asset", "BTC")).upper()
        floor = metadata.extra.get("floor")
        cap = metadata.extra.get("cap")

        # Spot PROVENANCE gate (2026-08-01). This is THE tradeable scalar-bracket
        # path (`should_trade=True`) and the fall-through target when the
        # coherent-ladder branch's own liveness guard trips — so without this the
        # ladder guard just routed the trade one function lower, where a
        # hardcoded 97,000 priced a real KXBTCD bracket. Same argument as that
        # guard's docstring: a band centred on a stale spot is confidently WRONG,
        # which is worse than absent.
        spot_live = self._live_spot(asset)
        if spot_live is None:
            return {
                "probability": 0.5,
                "confidence": 0.0,
                "model_type": "crypto_band",
                "should_trade": False,
                "asset": asset,
                "error": "no live spot (refusing the hardcoded default)",
            }
        spot = spot_live

        implied_vol = context.get("implied_vol")
        if implied_vol is not None and 0 < implied_vol <= MAX_SANE_VOL:
            vol = implied_vol
        else:
            # Also covers an absurd percent-scale implied_vol falling through
            # here to the realized/default fallback.
            realized_vol = self._realized_vol_from_context(context)
            vol = (
                realized_vol if realized_vol is not None else self._vols.get(asset, DEFAULT_BTC_VOL)
            )
        tte = self._time_to_expiry(metadata)

        if floor is None or cap is None or spot <= 0 or vol <= 0 or vol > MAX_SANE_VOL:
            # vol<=0 would make lognormal_p_above degenerate to a flat 0.5 → a
            # silent constant band prob; vol>MAX_SANE_VOL (percent-scale
            # contamination) would blow up sigma*sqrt(tte) and clamp the band
            # to the 0.01 floor — refuse instead in both cases (defensive —
            # the setter also guards, but implied_vol from context could be
            # out of range).
            return {
                "probability": 0.5,
                "confidence": 0.0,
                "model_type": "crypto_band",
                "should_trade": False,
                "error": "invalid bracket parameters",
            }

        if tte <= 0:
            # Expired: intrinsic — did spot land inside [floor, cap]?
            intrinsic = 0.99 if (float(floor) <= spot <= float(cap)) else 0.01
            return {
                "probability": intrinsic,
                "confidence": 0.0,
                "model_type": "crypto_band",
                "asset": asset,
                "spot": spot,
                "floor": floor,
                "cap": cap,
                "expired": True,
            }

        p_above = density_source_for(
            asset, spot=spot, vol=vol, tte=tte, v18=self._v18_density, rate=self._r
        )
        prob = band_probability_single(
            strike_type="between",
            floor=float(floor),
            cap=float(cap),
            p_above=p_above,
        )
        prob = max(0.01, min(0.99, prob))
        confidence = max(0.1, min(0.8, 1.0 / (1.0 + tte * 365)))
        return {
            "probability": prob,
            "confidence": confidence,
            "model_type": "crypto_band_bs",
            "should_trade": True,
            "band_prob_method": (
                "studentt_digital_spread"
                if self._v18_density and asset in self._v18_density
                else "bs_digital_spread"
            ),
            "asset": asset,
            "spot": spot,
            "floor": floor,
            "cap": cap,
            "vol": vol,
            "tte_years": round(tte, 6),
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
            # H4: Detect annualization factor from data interval.
            # Use the 'timestamp' column (not the index, which is RangeIndex
            # after reset_index in CryptoPriceService.get_prices()).
            annualization_factor = 365  # default: daily crypto
            ts_col = None
            if "timestamp" in prices.columns:
                ts_col = pd.to_datetime(prices["timestamp"])
            elif isinstance(prices.index, pd.DatetimeIndex):
                ts_col = prices.index
            if ts_col is not None and len(ts_col) >= 2:
                median_delta = pd.Series(ts_col[-31:]).diff().dropna().median()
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
            hour = metadata.extra.get("expiry_hour_utc", 23)
            minute = metadata.extra.get("expiry_minute_utc", 59)
            second = 59 if (hour == 23 and minute == 59) else 0
            expiry = datetime(year, month, day, hour, minute, second, tzinfo=UTC)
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
        full = self._get_options_implied_full(metadata, context)
        if full is None:
            return None
        return full["consensus"]

    def _get_options_implied_full(
        self,
        metadata: ContractMetadata,
        context: dict[str, Any],
    ) -> dict[str, float | None] | None:
        """Compute options-implied probabilities with per-method breakdown.

        Returns a dict with individual method probs and consensus, or None
        when no options data is available.  Keys:
            options_prob_zscore, options_prob_touch, options_prob_baw,
            options_prob_vertical, options_prob_disagreement, options_prob_mean
            (+ consensus — same as options_prob_mean).
        """
        chain_summaries = context.get("options_summaries")
        implied_vol = context.get("implied_vol")

        if chain_summaries is None and implied_vol is None:
            return None

        try:
            from sibyl.domains.crypto.options_implied import OptionsImpliedCalculator

            calc = OptionsImpliedCalculator()
            asset = str(metadata.extra.get("asset", "BTC")).upper()
            # Spot PROVENANCE gate (2026-08-01): every implied-prob method is a
            # function of moneyness (spot vs target), so a default spot produces
            # a wrong-but-confident expert vote that enters the stacker and the
            # options-divergence signal. None is this method's documented
            # "no options data" contract — the stack simply runs without it.
            spot_live = self._live_spot(asset)  # No BTC fallback for other assets (audit C-7)
            strike = float(metadata.extra.get("strike", 0))
            contract_type = metadata.contract_type

            if strike <= 0 or spot_live is None:
                return None
            spot = spot_live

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
            def _flip(p: float | None) -> float | None:
                if p is None:
                    return None
                return 1.0 - p if contract_type == "price_below" else p

            consensus = _flip(result.consensus)
            assert consensus is not None  # n_methods > 0 guarantees this

            return {
                "options_prob_zscore": _flip(result.zscore_prob),
                "options_prob_touch": _flip(result.touch_prob),
                "options_prob_baw": _flip(result.american_prob),
                "options_prob_vertical": _flip(result.vertical_spread_prob),
                "options_prob_disagreement": result.disagreement_std,
                "options_prob_mean": consensus,
                "consensus": consensus,
            }

        except Exception:
            logger.debug("Options-implied probability failed", exc_info=True)
            return None
