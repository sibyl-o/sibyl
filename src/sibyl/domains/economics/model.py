"""
Economics prediction model for Kalshi macro contracts.

Uses FRED macro data + economic calendar to estimate probabilities for
Fed rate, CPI, GDP, and payrolls binary contracts.

Architecture:
    Unlike crypto/NFL (XGBoost), this uses a rule-based model because
    economic events happen too infrequently for ML training (8-12x/year).
    The model estimates probabilities using:
    - Current FRED data (fed funds rate, yields, VIX)
    - Rate regime detection (tightening/easing/hold)
    - Yield curve inversion as recession signal
    - Prior release momentum

    Can be upgraded to ML as Kalshi trade history accumulates.

Usage:
    model = EconomicsPredictionModel()
    prob = model.predict("KXCPI-26FEB", metadata, macro=macro_data, as_of=now)
"""

from __future__ import annotations

import logging
import math
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.domains.base import ContractMetadata, PredictionModel, PredictionRefusedError
from sibyl.domains.economics.bayesian_expert import ImplausibleForecastError
from sibyl.domains.economics.distribution_model import TARGET_UNIT as _DISTRIBUTION_TARGET_UNIT
from sibyl.domains.economics.features import EconomicsFeatureExtractor
from sibyl.domains.economics.venue_terms import (
    pricing_threshold,
    series_ticker,
    settlement_unit,
)
from sibyl.learning.calibration import BayesianCalibrationTracker


def _safe_clamp(p: float, lo: float = 0.02, hi: float = 0.98) -> float:
    """Clamp probability to [lo, hi] with NaN safety.

    ``max(lo, min(hi, NaN))`` returns ``hi`` in CPython because NaN
    comparisons fall through — masquerades as a high-confidence prediction.
    Replace NaN with the midpoint before clamping.
    """
    if math.isnan(p):
        p = (lo + hi) / 2.0
    return max(lo, min(hi, p))


logger = logging.getLogger(__name__)

# Feature names each rule-based estimator actually reads, keyed by indicator.
#
# This is the denominator PredictionQualityGate Check 3 (feature_nan_ratio)
# uses via the prediction's `_model_feature_names`. It matters: the economics
# extractor declares an 83-feature superset while any one estimator consumes
# 5-9 of them, so gating on the extractor surface would compute a ~94% NaN
# ratio on a perfectly healthy prediction and block economics permanently.
# That is exactly the pathology Stream D1 (2026-05-27) fixed for crypto, where
# the extractor declared 217 features and v17 consumed 65.
#
# Keep in sync with the corresponding `_predict_*` method's `features.get(...)`
# calls — `tests/unit/domains/economics/test_model_emits_features.py` asserts
# these names stay a strict subset of what the extractor emits.
_RULE_BASED_INPUTS: dict[str, tuple[str, ...]] = {
    "RATE_CUTS": ("fed_funds_rate", "yield_curve", "rate_momentum", "vix"),
    "CPI": (
        "breakeven_10y",
        "breakeven_change_30d",
        "cpinow_estimate",
        "prior_cpi_yoy",
        "dxy",
        "dxy_change_30d",
        "surprise_direction",
    ),
    "GDP": (
        "gdpnow_estimate",
        "yield_curve",
        "ism_pmi",
        "ism_change",
        "hy_spread",
        "prior_gdp_qoq",
        "rate_trend_90d",
    ),
    "PAYROLLS": (
        "icsa_4wk_avg",
        "icsa_change_4w",
        "prior_payrolls_k",
        "mfg_employment",
        "ism_change",
        "hy_spread",
        "surprise_direction",
        "vix",
    ),
    "FED_DECISION": (
        "yield_curve",
        "rate_momentum",
        "vix",
        "fed_funds_rate",
        "breakeven_10y",
    ),
    "FED_COMBO": (
        "yield_curve",
        "rate_momentum",
        "vix",
        "fed_funds_rate",
        "breakeven_10y",
        "fed_dissent_count",
    ),
    "CPI_MAX_YOY": ("prior_cpi_yoy", "cpinow_estimate", "breakeven_10y"),
}

# The quantity each rule-based estimator reasons about, in the vocabulary of
# ``venue_terms.SERIES_SETTLEMENT_UNIT``. ``_predict_cpi`` thresholds a YoY nowcast,
# ``prior_cpi_yoy`` and breakevens, so it is a YoY estimator whatever the strike.
_RULE_BASED_TARGET_UNIT: dict[str, str] = {
    "CPI": "cpi_yoy_pct",
    "GDP": "gdp_qoq_saar_pct",
    "PAYROLLS": "payrolls_mom_change_k",
}

# KXFEDDECISION outcome codes (``H0``, ``H25``, ``H26``, ``C25``, ``C26``) whose
# pricing path has been verified to price the event the venue settles. EMPTY on
# purpose (#2594 step 3):
#
# * ``H{N>0}`` and ``C{N}``: until 2026-11-28 the parser mapped every ``H`` to "hold"
#   (the venue's H25 is "a Hike of 25bps") and set ``basis_points = N*25`` (C25 -> 625),
#   so the hike/cut paths priced a different event. The parser now reads the venue's
#   terms, but the hike/cut paths have never been checked against the event they now
#   receive (the ``basis_points >= 50`` halving was written for the old scale), so they
#   stay unverified.
# * ``H0``: the hold branch does not read ``basis_points``, but it does not read the
#   meeting either. ``_predict_fed_decision`` has no month input and the FedWatch blend
#   reads the SOONEST meeting, so every meeting's H0 gets one price. On gmk
#   (2026-10-18, 6h journal) 26OCT-H0 and 26DEC-H0 both read model_prob=0.5486 while
#   the venue priced them at 86-87 and 22-26: two different events, one number.
_VERIFIED_FED_DECISION_CODES: frozenset[str] = frozenset()

# Contracts whose refusal has been logged in this process: one WARNING per contract
# per process, not per cycle.
_REFUSAL_LOGGED: set[str] = set()

# Default base probability when we have no signal
_BASE_PROB = 0.5

# Confidence floor — we never claim high confidence on macro events
_MAX_CONFIDENCE = 0.65


class EconomicsPredictionModel(PredictionModel):
    """Rule-based economics prediction model.

    Estimates binary outcome probabilities for macro contracts using
    FRED data trends and economic calendar proximity.
    """

    # TTL for cached prediction features (48 hours — macro data is slow-moving)
    _CACHE_TTL_SECONDS = 48 * 3600

    def __init__(self, model_dir: str = "") -> None:
        self._model_dir = model_dir
        self._extractor = EconomicsFeatureExtractor()
        self.calibration_tracker: BayesianCalibrationTracker | None = None
        self._bayesian_expert: Any = None
        self._distribution_model: Any = None
        self._per_indicator_experts: dict[str, Any] = {}
        # Cache features at prediction time for settlement-time Bayes updates
        self._prediction_cache: dict[str, tuple[float, dict[str, float]]] = {}
        # Phase B #22 / audit F3: predict-time drift guard. Economics has no
        # trainer.py (Bayesian-only); the schema is emitted via
        # `scripts/emit_economics_feature_schema.py`. Loaded best-effort.
        self._feature_schema: Any | None = None
        self._schema_warn_seen: set[str] = set()
        self._load_bayesian_expert()
        self._load_distribution_model()
        self._load_feature_schema()

    def _load_feature_schema(self) -> None:
        """Load feature_schema.json from model_dir if present."""
        if not self._model_dir:
            return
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

    def _load_bayesian_expert(self) -> None:
        """Load Bayesian expert from model_dir/bayesian/ if available.

        Also loads per-indicator experts from model_dir/bayesian/per_indicator/{indicator}/
        which take priority over the global expert for their specific indicator.
        """
        if not self._model_dir:
            return
        bayesian_dir = Path(self._model_dir) / "bayesian"
        if not (bayesian_dir / "posterior.json").exists():
            return
        try:
            from sibyl.domains.economics.bayesian_expert import (
                EconomicsBayesianExpert,
            )

            self._bayesian_expert = EconomicsBayesianExpert.load(bayesian_dir)
            logger.info("Loaded economics Bayesian expert from %s", bayesian_dir)
        except Exception:
            logger.warning("Failed to load economics Bayesian expert", exc_info=True)

        # Load per-indicator experts
        per_ind_dir = bayesian_dir / "per_indicator"
        if per_ind_dir.is_dir():
            from sibyl.domains.economics.bayesian_expert import (
                EconomicsBayesianExpert,
            )

            for ind_dir in per_ind_dir.iterdir():
                if not ind_dir.is_dir():
                    continue
                if not (ind_dir / "posterior.json").exists():
                    continue
                indicator = ind_dir.name.upper()
                try:
                    expert = EconomicsBayesianExpert.load(ind_dir)
                    self._per_indicator_experts[indicator] = expert
                    logger.info(
                        "Loaded per-indicator Bayesian expert for %s from %s",
                        indicator,
                        ind_dir,
                    )
                except Exception:
                    logger.warning(
                        "Failed to load per-indicator expert for %s",
                        indicator,
                        exc_info=True,
                    )

    def _load_distribution_model(self) -> None:
        """Initialize the distribution model for CDF-based bracket pricing."""
        try:
            from sibyl.domains.economics.distribution_model import DistributionModel

            self._distribution_model = DistributionModel()
        except Exception:
            logger.warning("Failed to load distribution model", exc_info=True)

    def _predict_distribution(
        self,
        indicator: str,
        features: dict[str, float],
        threshold: float | None,
        direction: str | None,
    ) -> float | None:
        """Price a bracket contract via parametric CDF.

        Returns None if distribution pricing is not applicable (no threshold,
        no distribution model, or unsupported indicator).
        """
        if self._distribution_model is None:
            return None
        if threshold is None:
            return None

        from sibyl.domains.economics.distribution_model import DistributionModel

        dm: DistributionModel = self._distribution_model
        dm.set_estimate_from_features(indicator, features)

        if direction == "below":
            return dm.price_below(indicator, threshold)
        elif direction == "above":
            return dm.price_above(indicator, threshold)
        else:
            # No direction specified — default to "above" for bracket contracts
            return dm.price_above(indicator, threshold)

    @staticmethod
    def _model_feature_names(
        indicator: str,
        *,
        expert: Any = None,
    ) -> tuple[str, ...]:
        """Feature names that actually fed this prediction.

        Consumed by ``PredictionQualityGate`` Check 3 as the NaN-ratio
        denominator (see ``_RULE_BASED_INPUTS``). Returns an empty tuple for an
        unrecognised indicator with no expert, which makes the gate fall back
        to extractor scope — the documented default.

        Note the FedWatch blend inputs (``fedwatch_*``) are deliberately
        excluded: they arrive from a separate context source, not the FRED
        ingest, so their routine absence is not feature starvation and must not
        inflate the ratio.
        """
        names: set[str] = set(_RULE_BASED_INPUTS.get(indicator, ()))
        if expert is not None:
            try:
                names.update(expert.feature_names)
            except Exception:  # noqa: BLE001 - never break a prediction over telemetry
                logger.debug("could not read feature_names off %r", expert, exc_info=True)
        return tuple(sorted(names))

    def cache_features(self, contract_id: str, features: dict[str, float]) -> None:
        """Cache features for settlement-time Bayes updates."""
        self._prediction_cache[contract_id] = (time.monotonic(), features)

    def get_cached_features(self, contract_id: str) -> dict[str, float] | None:
        """Retrieve cached features if still within TTL."""
        entry = self._prediction_cache.get(contract_id)
        if entry is None:
            return None
        ts, features = entry
        if time.monotonic() - ts > self._CACHE_TTL_SECONDS:
            del self._prediction_cache[contract_id]
            return None
        return features

    def _pricing_path_units(self, indicator: str) -> dict[str, str | None]:
        """The declared target unit of every path that can contribute to a price.

        Mirrors ``predict_full``'s routing for a bracket indicator: the per-indicator
        expert (when loaded and distributional), then the distribution model and the
        rule-based estimator (its fallbacks), plus the global Bayesian expert, which
        is blended into every price when it is fitted. A path that declares no unit
        maps to None.
        """
        units: dict[str, str | None] = {}
        expert = self._per_indicator_experts.get(indicator)
        if expert is not None and expert.is_distributional:
            units["per_indicator_expert"] = getattr(expert, "target_unit", None)
        if self._distribution_model is not None:
            units["distribution_model"] = _DISTRIBUTION_TARGET_UNIT.get(indicator)
        units["rule_based"] = _RULE_BASED_TARGET_UNIT.get(indicator)
        if self._bayesian_expert is not None and self._bayesian_expert.is_fitted:
            units["global_bayesian_blend"] = getattr(self._bayesian_expert, "target_unit", None)
        return units

    def _refusal_reason(self, contract_id: str, metadata: ContractMetadata) -> str | None:
        """Why this model must not price the contract, or None when it may.

        Two gates, both fail closed:

        1. Unit: when the contract's series declares the unit it settles on
           (``venue_terms.SERIES_SETTLEMENT_UNIT``), every pricing path must declare
           that same unit. One mismatched path refuses the contract, because any path
           can end up supplying the price (the fallbacks run when the expert fails).
           KXCPI settles on ``cpi_mom_pct`` and every CPI path is ``cpi_yoy_pct``
           (#2593).
        2. Outcome code: a KXFEDDECISION contract prices only when its code is in
           ``_VERIFIED_FED_DECISION_CODES`` (#2594).
        """
        indicator = metadata.extra.get("indicator", "")
        # Both gates key on EVERY identity the caller handed in: the contract_id, the
        # metadata's raw_id and the parsed indicator. Keying on one alone failed open
        # when the other disagreed (a KXFEDDECISION id with bare metadata priced at
        # 0.5; KXCPI metadata under another contract_id priced at 0.98).
        ids = [i for i in dict.fromkeys((contract_id, metadata.raw_id or "")) if i]
        fed_ids = [i for i in ids if series_ticker(i) == "KXFEDDECISION"]
        if indicator == "FED_DECISION" or fed_ids:
            fed_id = fed_ids[0] if fed_ids else contract_id
            code = fed_id.strip().upper().rsplit("-", 1)[-1]
            if code not in _VERIFIED_FED_DECISION_CODES:
                return (
                    f"fed_decision_code_unverified code={code} "
                    "(#2594: the hike/cut paths are unverified on the venue's terms; H0 is "
                    "meeting-blind)"
                )
        for gated_id in ids:
            contract_unit = settlement_unit(gated_id)
            if contract_unit is None:
                continue
            path_units = self._pricing_path_units(indicator)
            mismatched = {path: u for path, u in path_units.items() if u != contract_unit}
            if mismatched:
                return (
                    f"unit_mismatch series={series_ticker(gated_id)} "
                    f"settles={contract_unit} paths={mismatched} (#2593)"
                )
        return None

    def predict_full(
        self,
        contract_id: str,
        metadata: ContractMetadata,
        **context: Any,
    ) -> dict[str, Any]:
        """Produce full prediction with confidence.

        Raises:
            PredictionRefusedError: the contract has no correct pricing path
                (``_refusal_reason``). No fallback runs and nothing is cached.
        """
        refusal = self._refusal_reason(contract_id, metadata)
        if refusal is not None:
            if contract_id not in _REFUSAL_LOGGED:
                _REFUSAL_LOGGED.add(contract_id)
                logger.warning(
                    "ECON_PRICING_REFUSED contract=%s reason=%s — no prediction, no fallback",
                    contract_id,
                    refusal,
                )
            raise PredictionRefusedError(contract_id, refusal)

        macro = context.get("macro")
        as_of = context.get("as_of", datetime.now(UTC))
        prior_value = context.get("prior_value")
        prior_surprise = context.get("prior_surprise")

        features = self._extractor.extract(
            macro,
            as_of,
            prior_value=prior_value,
            prior_surprise=prior_surprise,
            nowcast_data=context.get("nowcast_data"),
            consensus_data=context.get("consensus_data"),
            fedwatch_data=context.get("fedwatch_data"),
            fed_llm_data=context.get("fed_llm_data"),
            fmp_macro_data=context.get("fmp_macro_data"),
            equity_signals=context.get("equity_signals"),
        )

        # Phase B #22 / audit F3: predict-time feature_schema drift guard.
        if self._feature_schema is not None and features:
            from sibyl.models.feature_schema import FeatureSchemaError

            try:
                self._feature_schema.validate(features)
            except FeatureSchemaError as exc:
                fingerprint = str(exc)
                if fingerprint not in self._schema_warn_seen:
                    self._schema_warn_seen.add(fingerprint)
                    logger.warning(
                        "feature_schema drift in economics model %s: %s",
                        self._model_dir or "<default>",
                        exc,
                    )

        indicator = metadata.extra.get("indicator", "")
        threshold = metadata.extra.get("threshold")
        direction = metadata.extra.get("direction")
        if threshold is not None:
            # The venue settles on the PUBLISHED (rounded) value, strictly: "more than
            # 0.2% (single-decimal)" is the unrounded value at or above 0.25. Every
            # pricing path below takes this cut-point (venue_terms).
            threshold = pricing_threshold(indicator, direction, threshold)

        # Cache features for settlement-time Bayes updates
        self.cache_features(contract_id, features)

        # Try per-indicator Bayesian expert first (e.g. CPI-specific model)
        per_ind_expert = self._per_indicator_experts.get(indicator)
        has_dist = per_ind_expert is not None and per_ind_expert.is_distributional
        if has_dist and threshold is not None:
            assert per_ind_expert is not None
            try:
                p = per_ind_expert.predict_bracket(
                    features,
                    per_ind_expert.feature_names,
                    lower=threshold if direction != "below" else None,
                    upper=threshold if direction == "below" else None,
                )
                result: dict[str, Any] = {
                    "probability": _safe_clamp(p),
                    "confidence": min(abs(p - 0.5) * 2, _MAX_CONFIDENCE),
                    "features": features,
                    "indicator": indicator,
                    "model_type": f"per_indicator_bayesian_{indicator.lower()}",
                    # Private, for PredictionQualityGate Check 3 (feature NaN
                    # ratio). Scoped to the expert's own trained inputs.
                    "_features": features,
                    "_model_feature_names": self._model_feature_names(
                        indicator, expert=per_ind_expert
                    ),
                }
                return result
            except ImplausibleForecastError as exc:
                # NOT a generic failure: the expert produced a NUMBER, and the
                # number was outside what that indicator can plausibly print
                # (the un-standardized-coefficient conditioning failure
                # documented on INDICATOR_MU_PLAUSIBLE_RANGE). Caught ahead of
                # the generic handler and logged with the reason, because a
                # silent abstention is indistinguishable from an expert that was
                # never loaded — and this one is a signal that the artifact
                # needs a retrain, not that the model_dir is misconfigured.
                logger.warning(
                    "Per-indicator %s expert ABSTAINED — implausible forecast (%s); "
                    "pricing falls back to the rule-based estimator",
                    indicator,
                    exc,
                )
            except Exception:
                logger.warning(
                    "Per-indicator expert failed for %s, falling back",
                    indicator,
                    exc_info=True,
                )

        # Non-bracket indicators: route directly (not CDF-priceable)
        if indicator == "FED_DECISION":
            prob = self._predict_fed_decision(features, metadata.extra)
        elif indicator == "FED_COMBO":
            prob = self._predict_fed_combo(features, metadata.extra)
        elif indicator == "CPI_MAX_YOY":
            prob = self._predict_cpi_max_yoy(features, metadata.extra)
        else:
            # Try distribution-based pricing first (for bracket contracts)
            dist_prob = self._predict_distribution(
                indicator,
                features,
                threshold,
                direction,
            )

            if dist_prob is not None:
                prob = dist_prob
            # Fall back to rule-based estimators
            elif indicator == "RATE_CUTS":
                prob = self._predict_rate_cuts(features, threshold)
            elif indicator == "CPI":
                prob = self._predict_cpi(features, threshold, direction)
            elif indicator == "GDP":
                prob = self._predict_gdp(features, threshold, direction)
            elif indicator == "PAYROLLS":
                prob = self._predict_payrolls(features, threshold, direction)
            else:
                prob = _BASE_PROB

        # Use FedWatch as informed prior for rate contracts.
        # NOTE: This blend overwrites the model's probability (including
        # any CDF-derived estimate from the distribution model).  The
        # rationale is that FedWatch pricing reflects aggregated market
        # intelligence that is typically better calibrated than our
        # rule-based model for short-horizon rate decisions.  The blend
        # weights (60% / 70% FedWatch) are heuristic; if the Bayesian
        # expert is active, it provides an additional blend layer.
        if indicator == "RATE_CUTS":
            fedwatch_cut = features.get("fedwatch_cut_prob", float("nan"))
            if not math.isnan(fedwatch_cut):
                # Blend: 40% our model + 60% FedWatch (market is usually right)
                prob = 0.4 * prob + 0.6 * fedwatch_cut
        elif indicator == "FED_DECISION":
            action = metadata.extra.get("action", "hold")
            if action == "hold":
                fw_hold = features.get("fedwatch_hold_prob", float("nan"))
                if not math.isnan(fw_hold):
                    prob = 0.3 * prob + 0.7 * fw_hold
            elif action == "cut":
                fw_cut = features.get("fedwatch_cut_prob", float("nan"))
                if not math.isnan(fw_cut):
                    prob = 0.3 * prob + 0.7 * fw_cut

        # Clamp to [0.02, 0.98] — never be absolutely certain about macro events
        prob = _safe_clamp(prob)

        # Blend with Bayesian expert if available
        bayesian_prob = None
        model_type = "rule_based"
        if self._bayesian_expert is not None and self._bayesian_expert.is_fitted:
            try:
                bayesian_prob = self._bayesian_expert.predict_single(
                    features,
                    self._bayesian_expert.feature_names,
                )
                prob = 0.5 * prob + 0.5 * bayesian_prob
                model_type = "rule_based+bayesian"
            except Exception:
                logger.warning("Bayesian expert prediction failed", exc_info=True)

        if self.calibration_tracker is not None:
            prob = self.calibration_tracker.adjusted_prob(prob)

        # Confidence: use distribution model's sigma-based confidence when
        # available (replaces hardcoded 0.65 cap). Falls back to the
        # original heuristic for non-bracket contracts.
        if self._distribution_model is not None and threshold is not None:
            from sibyl.domains.economics.distribution_model import DistributionModel

            dm: DistributionModel = self._distribution_model
            confidence = dm.get_confidence(indicator)
        else:
            confidence = min(abs(prob - 0.5) * 2, _MAX_CONFIDENCE)

        result = {
            "probability": prob,
            "confidence": confidence,
            "features": features,
            "indicator": indicator,
            "model_type": model_type,
            # Private, for PredictionQualityGate Check 3 (feature NaN ratio).
            # Until this was emitted, the gate's NaN check silently never
            # applied to economics at all — only crypto emitted these keys.
            "_features": features,
            "_model_feature_names": self._model_feature_names(
                indicator,
                expert=self._bayesian_expert if bayesian_prob is not None else None,
            ),
        }
        if bayesian_prob is not None:
            result["bayesian_prob"] = bayesian_prob
        return result

    def _predict_rate_cuts(
        self,
        features: dict[str, float],
        threshold: float | None,
    ) -> float:
        """Predict probability of N or more rate cuts.

        This prices a TAIL. The venue lists KXRATECUTCOUNT-*-T{N} as "Exactly N cuts"
        (strike_type ``between``, floor = cap = N; venue_terms), so this prices a
        different event from the one that settles. The series stays off the curated
        contract list until this prices a point mass (a test pins that).

        Uses yield curve inversion, fed funds rate momentum, and VIX
        as signals for likely Fed easing.
        """
        prob = _BASE_PROB
        adjustments: list[float] = []

        ff_rate = features.get("fed_funds_rate", float("nan"))
        yield_curve = features.get("yield_curve", float("nan"))
        rate_momentum = features.get("rate_momentum", float("nan"))
        vix = features.get("vix", float("nan"))

        # Inverted yield curve → recession risk → more rate cuts likely
        if not math.isnan(yield_curve):
            if yield_curve < -0.5:
                adjustments.append(0.15)  # Deeply inverted → cuts likely
            elif yield_curve < 0:
                adjustments.append(0.08)
            elif yield_curve > 1.0:
                adjustments.append(-0.10)  # Steep curve → no urgency

        # Rate is already high → more room to cut
        if not math.isnan(ff_rate):
            if ff_rate > 5.0:
                adjustments.append(0.10)
            elif ff_rate > 4.0:
                adjustments.append(0.05)
            elif ff_rate < 2.0:
                adjustments.append(-0.10)  # Already low → cuts less likely

        # Recent rate momentum (has the Fed been cutting?)
        if not math.isnan(rate_momentum):
            if rate_momentum < -0.25:
                adjustments.append(0.10)  # Cutting trend
            elif rate_momentum > 0.25:
                adjustments.append(-0.10)  # Hiking trend

        # High VIX → financial stress → more likely to cut
        if not math.isnan(vix):
            if vix > 30:
                adjustments.append(0.08)
            elif vix > 25:
                adjustments.append(0.04)

        # More cuts demanded by threshold → lower probability
        if threshold is not None and threshold > 3:
            adjustments.append(-0.05 * (threshold - 3))

        for adj in adjustments:
            prob += adj

        return prob

    def _predict_cpi(
        self,
        features: dict[str, float],
        threshold: float | None,
        direction: str | None,
    ) -> float:
        """Predict CPI binary outcome.

        Uses breakeven inflation (10Y TIPS), CPI nowcast, prior CPI momentum,
        DXY trend, and surprise persistence.
        """
        prob = _BASE_PROB
        adjustments: list[float] = []

        dxy = features.get("dxy", float("nan"))
        breakeven_10y = features.get("breakeven_10y", float("nan"))
        cpinow = features.get("cpinow_estimate", float("nan"))
        prior_cpi = features.get("prior_cpi_yoy", float("nan"))

        # Breakeven 10Y: the #1 CPI predictor in the Bayesian expert.
        # Rising breakevens = market expects higher inflation.
        if not math.isnan(breakeven_10y):
            if breakeven_10y > 2.8:
                adjustments.append(0.08)  # Elevated inflation expectations
            elif breakeven_10y > 2.4:
                adjustments.append(0.04)  # Above-target expectations
            elif breakeven_10y < 1.8:
                adjustments.append(-0.06)  # Well-anchored expectations

            # Breakeven change adds momentum signal
            be_change = features.get("breakeven_change_30d", float("nan"))
            if not math.isnan(be_change):
                if be_change > 0.15:
                    adjustments.append(0.04)  # Rising inflation expectations
                elif be_change < -0.15:
                    adjustments.append(-0.04)  # Falling inflation expectations

        # CPI nowcast: direct CDF-like reasoning
        if not math.isnan(cpinow):
            if cpinow > 3.5:
                adjustments.append(0.08)
            elif cpinow > 3.0:
                adjustments.append(0.04)
            elif cpinow < 2.0:
                adjustments.append(-0.06)

        # Prior CPI YoY momentum — CPI is autocorrelated at monthly freq
        if not math.isnan(prior_cpi):
            if prior_cpi > 3.5:
                adjustments.append(0.05)
            elif prior_cpi < 2.0:
                adjustments.append(-0.04)

        # Strong dollar → lower CPI
        if not math.isnan(dxy):
            dxy_change = features.get("dxy_change_30d", float("nan"))
            if not math.isnan(dxy_change):
                if dxy_change > 2.0:
                    adjustments.append(-0.06)  # Dollar strengthening → lower CPI
                elif dxy_change < -2.0:
                    adjustments.append(0.06)  # Dollar weakening → higher CPI

        # Prior surprise persistence — CPI surprises tend to cluster
        surprise = features.get("surprise_direction", float("nan"))
        if not math.isnan(surprise):
            adjustments.append(surprise * 0.05)

        for adj in adjustments:
            prob += adj

        # Adjust for direction (above/below threshold)
        if direction == "below":
            prob = 1.0 - prob

        return prob

    def _predict_gdp(
        self,
        features: dict[str, float],
        threshold: float | None,
        direction: str | None,
    ) -> float:
        """Predict GDP binary outcome.

        Uses yield curve, IP:Manufacturing, HY spreads, GDPNow,
        prior GDP momentum, and rate trend.
        """
        prob = _BASE_PROB
        adjustments: list[float] = []

        yield_curve = features.get("yield_curve", float("nan"))
        rate_trend = features.get("rate_trend_90d", float("nan"))
        ism_pmi = features.get("ism_pmi", float("nan"))
        hy_spread = features.get("hy_spread", float("nan"))
        prior_gdp = features.get("prior_gdp_qoq", float("nan"))
        gdpnow = features.get("gdpnow_estimate", float("nan"))

        # GDPNow estimate: use directly if available (~0.8pp RMSE accuracy)
        if not math.isnan(gdpnow):
            if gdpnow > 3.0:
                adjustments.append(0.10)
            elif gdpnow > 2.0:
                adjustments.append(0.05)
            elif gdpnow < 0.0:
                adjustments.append(-0.12)
            elif gdpnow < 1.0:
                adjustments.append(-0.06)

        # Inverted yield curve → recession signal → lower GDP
        if not math.isnan(yield_curve):
            if yield_curve < -0.5:
                adjustments.append(-0.12)
            elif yield_curve < 0:
                adjustments.append(-0.06)
            elif yield_curve > 1.0:
                adjustments.append(0.05)

        # IPMAN (Industrial Production: Manufacturing) leads GDP by 1-2 quarters
        if not math.isnan(ism_pmi):
            ism_change = features.get("ism_change", float("nan"))
            if not math.isnan(ism_change):
                if ism_change > 1.0:
                    adjustments.append(0.06)  # Rising manufacturing
                elif ism_change < -1.0:
                    adjustments.append(-0.06)  # Declining manufacturing

        # HY spread > 5% → recession signal → lower GDP
        if not math.isnan(hy_spread):
            if hy_spread > 6.0:
                adjustments.append(-0.10)
            elif hy_spread > 5.0:
                adjustments.append(-0.06)

        # Prior GDP momentum (GDP surprises auto-correlate)
        if not math.isnan(prior_gdp):
            if prior_gdp > 3.0:
                adjustments.append(0.05)
            elif prior_gdp < 0.0:
                adjustments.append(-0.08)

        # Rate trend down → easing → growth support
        if not math.isnan(rate_trend):
            if rate_trend < -0.3:
                adjustments.append(0.05)  # Easing
            elif rate_trend > 0.3:
                adjustments.append(-0.05)  # Tightening

        for adj in adjustments:
            prob += adj

        if direction == "below":
            prob = 1.0 - prob

        return prob

    def _predict_payrolls(
        self,
        features: dict[str, float],
        threshold: float | None,
        direction: str | None,
    ) -> float:
        """Predict payrolls binary outcome.

        Uses ICSA (initial claims), manufacturing employment, HY spreads,
        prior payrolls momentum, VIX, and surprise persistence.
        """
        prob = _BASE_PROB
        adjustments: list[float] = []

        vix = features.get("vix", float("nan"))
        surprise = features.get("surprise_direction", float("nan"))
        icsa_4wk = features.get("icsa_4wk_avg", float("nan"))
        icsa_change = features.get("icsa_change_4w", float("nan"))
        prior_payrolls = features.get("prior_payrolls_k", float("nan"))
        mfg_emp = features.get("mfg_employment", float("nan"))
        hy_spread = features.get("hy_spread", float("nan"))

        # ICSA 4-week average: claims > 300K signals weakening labor market
        # (Initial claims lead NFP by ~4 weeks)
        if not math.isnan(icsa_4wk):
            if icsa_4wk > 350:
                adjustments.append(-0.12)  # Sharply rising claims
            elif icsa_4wk > 300:
                adjustments.append(-0.06)  # Elevated claims
            elif icsa_4wk < 200:
                adjustments.append(0.06)  # Very tight labor market

        # ICSA change: accelerating claims = additional negative signal
        if not math.isnan(icsa_change):
            if icsa_change > 30:
                adjustments.append(-0.05)  # Claims accelerating
            elif icsa_change < -30:
                adjustments.append(0.04)  # Claims improving

        # Prior payrolls momentum (strong hiring tends to persist)
        if not math.isnan(prior_payrolls):
            if prior_payrolls > 200:
                adjustments.append(0.06)
            elif prior_payrolls < 50:
                adjustments.append(-0.06)

        # Manufacturing employment change as secondary signal
        if not math.isnan(mfg_emp):
            mfg_change = features.get("ism_change", float("nan"))
            if not math.isnan(mfg_change):
                if mfg_change > 0:
                    adjustments.append(0.03)
                elif mfg_change < -1:
                    adjustments.append(-0.03)

        # HY spread: wide spreads predict labor market weakness
        if not math.isnan(hy_spread):
            if hy_spread > 5.0:
                adjustments.append(-0.08)
            elif hy_spread > 4.0:
                adjustments.append(-0.04)

        # Payrolls surprises cluster (momentum in hiring)
        if not math.isnan(surprise):
            adjustments.append(surprise * 0.06)

        # High VIX → economic uncertainty → weaker labor
        if not math.isnan(vix):
            if vix > 30:
                adjustments.append(-0.08)
            elif vix > 25:
                adjustments.append(-0.04)

        for adj in adjustments:
            prob += adj

        if direction == "below":
            prob = 1.0 - prob

        return prob

    def _predict_fed_decision(
        self,
        features: dict[str, float],
        extra: dict,
    ) -> float:
        """Predict probability of a specific Fed decision (hold/cut/hike).

        Uses yield curve, rate momentum, VIX, and fed funds rate level
        to estimate the likelihood of each action type.
        """
        action = extra.get("action", "hold")
        basis_points = extra.get("basis_points", 0)

        yield_curve = features.get("yield_curve", float("nan"))
        rate_momentum = features.get("rate_momentum", float("nan"))
        vix = features.get("vix", float("nan"))
        ff_rate = features.get("fed_funds_rate", float("nan"))

        if action == "hold":
            prob = 0.60  # Base: Fed holds more often than not
            if not math.isnan(rate_momentum):
                if abs(rate_momentum) < 0.10:
                    prob += 0.10  # Stable rates → hold likely
                elif abs(rate_momentum) > 0.25:
                    prob -= 0.15  # Active policy → hold less likely
            if not math.isnan(vix) and vix < 20:
                prob += 0.05  # Calm markets → hold likely
            if not math.isnan(yield_curve) and -0.3 < yield_curve < 0.5:
                prob += 0.05  # Flat-ish curve → no urgency
            return prob

        elif action == "cut":
            prob = 0.25  # Base: cuts happen ~25% of meetings
            if not math.isnan(yield_curve) and yield_curve < -0.5:
                prob += 0.15
            elif not math.isnan(yield_curve) and yield_curve < 0:
                prob += 0.08
            if not math.isnan(rate_momentum) and rate_momentum < -0.25:
                prob += 0.10
            if not math.isnan(ff_rate) and ff_rate > 5.0:
                prob += 0.08
            if not math.isnan(vix) and vix > 30:
                prob += 0.08
            # 50bp cut is roughly half as likely as 25bp
            if basis_points >= 50:
                prob *= 0.5
            return prob

        else:  # hike
            prob = 0.15  # Base: hikes are less common in current regime
            if not math.isnan(rate_momentum) and rate_momentum > 0.25:
                prob += 0.12
            if not math.isnan(ff_rate) and ff_rate < 3.0:
                prob += 0.08  # Low rates → room to hike
            breakeven = features.get("breakeven_10y", float("nan"))
            if not math.isnan(breakeven) and breakeven > 3.0:
                prob += 0.10  # High inflation expectations → hike pressure
            if basis_points >= 50:
                prob *= 0.5
            return prob

    def _predict_fed_combo(
        self,
        features: dict[str, float],
        extra: dict,
    ) -> float:
        """Predict probability of a combined Fed decision + dissent outcome.

        P(combo) ≈ P(rate_decision) × P(dissents ≤ threshold).
        Dissent probability uses a historical base rate: ~85% of meetings
        have 0-1 dissents, ~95% have ≤ 2.
        """
        rate_change = extra.get("rate_change", 0)
        dissent_threshold = extra.get("dissent_threshold", 0)

        # Map rate_change to equivalent fed_decision action
        if rate_change == 0:
            action = "hold"
            bp = 0
        elif rate_change < 0:
            action = "cut"
            bp = abs(rate_change)
        else:
            action = "hike"
            bp = rate_change

        synthetic_extra = {"action": action, "basis_points": bp}
        p_decision = self._predict_fed_decision(features, synthetic_extra)

        # Dissent probability: historical FOMC dissent rates
        # 0 dissents: ~70%, ≤1: ~85%, ≤2: ~95%, ≤3: ~99%
        dissent_probs = {0: 0.70, 1: 0.85, 2: 0.95, 3: 0.99}
        p_dissent = dissent_probs.get(
            dissent_threshold,
            1.0 if dissent_threshold > 3 else 0.50,
        )

        # Adjust dissent probability based on how unusual the decision is
        fed_dissent = features.get("fed_dissent_count", float("nan"))
        if not math.isnan(fed_dissent):
            if fed_dissent >= 2:
                p_dissent *= 0.85  # Recent dissent → more likely again

        return p_decision * p_dissent

    def _predict_cpi_max_yoy(
        self,
        features: dict[str, float],
        extra: dict,
    ) -> float:
        """Predict P(max CPI YoY > threshold over remaining year).

        Uses: P = 1 - (1 - p_single)^effective_N
        where p_single is the monthly exceedance probability,
        effective_N adjusts for CPI autocorrelation (~3 months).
        """
        threshold = extra.get("threshold", 3.0)
        year = extra.get("year", 2027)

        # Estimate monthly exceedance probability from current CPI data
        prior_cpi = features.get("prior_cpi_yoy", float("nan"))
        cpinow = features.get("cpinow_estimate", float("nan"))
        breakeven = features.get("breakeven_10y", float("nan"))

        # Use best available CPI estimate
        if not math.isnan(cpinow):
            current_cpi = cpinow
        elif not math.isnan(prior_cpi):
            current_cpi = prior_cpi
        else:
            current_cpi = 2.5  # Assume ~target

        # If current CPI already above threshold, very likely to exceed
        if current_cpi >= threshold:
            return 0.92

        # Distance from threshold in standard deviations
        # CPI monthly volatility ≈ 0.3-0.4pp
        cpi_vol = 0.35
        z = (threshold - current_cpi) / cpi_vol

        # Breakeven inflation adjusts our CPI drift estimate
        drift = 0.0
        if not math.isnan(breakeven):
            if breakeven > 2.8:
                drift = 0.05  # Market expects higher inflation
            elif breakeven < 1.8:
                drift = -0.05

        # Single-month exceedance: P(CPI > threshold) ≈ Φ(-z + drift)
        p_single = 0.5 * math.erfc((z - drift) / math.sqrt(2))
        # Same NaN-laundering shape as the clamps in bayesian_expert.py:
        # a bare max(0.01, min(0.95, NaN)) returns 0.95.
        p_single = _safe_clamp(p_single, 0.01, 0.95)

        # Remaining months in the year (approximate)
        from datetime import datetime as dt

        now = dt.now(tz=UTC)
        if year > now.year:
            remaining_months = 12
        else:
            remaining_months = max(1, 12 - now.month)

        # Autocorrelation correction: CPI readings are ~3-month autocorrelated
        effective_n = max(1.0, remaining_months / 3.0)

        # P(max > threshold) = 1 - (1 - p_single)^effective_N
        prob = 1.0 - (1.0 - p_single) ** effective_n
        return float(prob)
