"""Weather prediction model — CDF + XGBoost ensemble forecast.

Two-layer model:
    1. CDF baseline: bias-corrected GFS normal-CDF (always available)
    2. XGBoost ensemble: trained classifier for P(actual > threshold)
       Loaded from model_dir/xgb_model.json if present, graceful fallback.

Blending: probability = xgb_weight × xgb_prob + cdf_weight × cdf_prob
Default weights: 60% XGBoost, 40% CDF (when XGBoost available).
Optional Bayesian expert further blends if loaded.

The key edge comes from bias correction + learned nonlinear patterns
(wind chill, diurnal range, city-specific forecast skill).

Usage:
    model = WeatherPredictionModel(model_dir="models/weather_v2")
    prob = model.predict("KXHIGH-26JAN15-CHI-T35", metadata)
"""

from __future__ import annotations

import json
import logging
import math
import time
from pathlib import Path
from typing import Any, TypeGuard

from sibyl.domains.base import ContractMetadata, PredictionModel
from sibyl.domains.weather.data.bias_correction import BiasCorrector
from sibyl.learning.prob_convention import YES_PROB_ATTESTED_BY_KEY

logger = logging.getLogger(__name__)


def is_tradeable(prediction: dict[str, Any] | None) -> TypeGuard[dict[str, Any]]:
    """False when the model declined, was uninformed, or returned an unusable number.

    ONE predicate, so a consumer cannot accidentally check a weaker condition than the
    next consumer. `if prediction is None` was that weaker condition: `_no_prediction`
    returns a dict, so every strategy read a refusal's 0.5 placeholder as a forecast.

    Typed `TypeGuard`, NOT `TypeIs`. Both narrow the True branch — after
    `if not is_tradeable(p): continue`, `p` is `dict[str, Any]` below it. `TypeIs` ALSO
    narrows the False branch to the complement, `None`, and False does not mean None: a
    refusal IS a dict. Under `TypeIs` mypy read the refusal branch as `p: None`, marked
    code there that handles the dict (logging its `skip_reason`) unreachable, and stopped
    type-checking it.

    Rejects, in order: nothing at all; an explicit refusal; a stated skip_reason; a
    non-finite or out-of-range probability; and a confidence at or below the floor
    `PredictionQualityGate` uses, so a strategy that bypasses the gate still cannot
    trade what the gate would have blocked.
    """
    if not prediction:
        return False
    if prediction.get("should_trade") is False or prediction.get("skip_reason"):
        return False
    try:
        prob = float(prediction["probability"])
        conf = float(prediction.get("confidence", 1.0))
    except (KeyError, TypeError, ValueError):
        return False
    if not (math.isfinite(prob) and 0.0 <= prob <= 1.0):
        return False
    return math.isfinite(conf) and conf > 1e-6


# Unreliable cities: marine layer, mountain effects cause
# GFS forecast errors larger than typical bias correction can handle.
DEFAULT_UNRELIABLE_CITIES: set[str] = {"SFO"}  # Marine layer


def _normal_cdf(x: float) -> float:
    """Standard normal CDF using math.erfc (no scipy).

    Guards NaN/inf to prevent propagation (matches crypto/model.py pattern).
    """
    if math.isnan(x) or math.isinf(x):
        return 0.5
    return 0.5 * math.erfc(-x / math.sqrt(2))


def _safe_clamp(p: float, lo: float = 0.01, hi: float = 0.99) -> float:
    """Clamp probability to [lo, hi] with NaN safety.

    ``max(lo, min(hi, NaN))`` returns ``hi`` in CPython because NaN
    comparisons fall through both bounds — masquerades as a high-confidence
    prediction. Replace NaN with the bounds midpoint (uninformative) before
    clamping.
    """
    if math.isnan(p):
        p = (lo + hi) / 2.0
    return max(lo, min(hi, p))


def _lognormal_exceedance(threshold: float, mu_ln: float, sigma_ln: float) -> float:
    """P(X > threshold) where X ~ LogNormal(mu_ln, sigma_ln).

    Uses _normal_cdf internally: log-normal CDF is just normal CDF of log(x).
    """
    if threshold <= 0:
        return 1.0
    z = (math.log(threshold) - mu_ln) / sigma_ln
    return 1.0 - _normal_cdf(z)


def _precip_probability(
    threshold: float,
    forecast_amount: float,
    p_zero: float,
    sigma_ln: float = 0.8,
) -> float:
    """P(precip > threshold) using zero-inflated log-normal.

    Model: mixture of point mass at 0 and log-normal for non-zero amounts.
    P(X > t) = (1 - p_zero) × P(Y > t | Y > 0)

    Args:
        threshold: Precipitation threshold in inches.
        forecast_amount: GFS forecast amount in inches.
        p_zero: Probability of zero precip (0-1).
        sigma_ln: Log-normal shape parameter.

    Returns:
        Probability of exceeding threshold, clamped to [0.01, 0.99].
    """
    p_zero = max(0.0, min(1.0, p_zero))

    # Negative thresholds are physically meaningless for precipitation
    threshold = max(0.0, threshold)

    if forecast_amount <= 0:
        # No precipitation forecast: P(X > 0) = 1 - p_zero (small),
        # P(X > t) for t > 0 is essentially zero.
        if threshold <= 0:
            return _safe_clamp(1.0 - p_zero)
        return 0.01

    # Log-normal parameters: mu chosen so median = forecast_amount
    mu_ln = math.log(max(forecast_amount, 0.001))
    prob_exceed = (1.0 - p_zero) * _lognormal_exceedance(threshold, mu_ln, sigma_ln)
    return _safe_clamp(prob_exceed)


# City-specific snow midpoints — some cities snow at higher temps (elevation,
# lake effect) while others need colder air (marine influence).
_SNOW_MIDPOINT_F: dict[str, float] = {
    "DEN": 38.0,  # High elevation — snows at warmer surface temps
    "MSP": 35.0,  # Continental, efficient cold air
    "CHI": 35.0,  # Lake effect
    "BOS": 35.0,
    "NYC": 36.0,
    "DTW": 35.0,
    "STL": 36.0,
    "DCA": 36.0,
    "SEA": 37.0,  # Marine influence
    "ATL": 34.0,  # Rare snow, needs very cold
    "DFW": 34.0,
    "SFO": 40.0,  # Extremely rare
    "LAX": 40.0,
    "MIA": 40.0,
    "PHX": 40.0,
}
_DEFAULT_SNOW_MIDPOINT_F = 36.0
_SNOW_LOGISTIC_SCALE = 3.0


def _snow_p_zero_from_temp(
    temp_f: float,
    midpoint: float = _DEFAULT_SNOW_MIDPOINT_F,
    scale: float = _SNOW_LOGISTIC_SCALE,
) -> float:
    """Smooth P(no snow) from temperature using logistic function.

    ~0.95 at midpoint+9°F, ~0.5 at midpoint, ~0.05 at midpoint-9°F.
    Much better than a hard gate — captures the gradual transition zone.
    """
    return 1.0 / (1.0 + math.exp(-(temp_f - midpoint) / scale))


def _pava_increasing(values: list[float]) -> list[float]:
    """Pool Adjacent Violators Algorithm for isotonic (non-decreasing) regression.

    Runs in O(n). Guarantees output[i] <= output[i+1].
    """
    n = len(values)
    if n <= 1:
        return list(values)

    result = list(values)
    # Merge violating blocks
    block_size = [1] * n

    i = 0
    while i < n - 1:
        if result[i] > result[i + 1]:
            # Merge blocks: average the values
            total = result[i] * block_size[i] + result[i + 1] * block_size[i + 1]
            new_size = block_size[i] + block_size[i + 1]
            avg = total / new_size
            result[i] = avg
            block_size[i] = new_size
            # Remove i+1
            result.pop(i + 1)
            block_size.pop(i + 1)
            n -= 1
            # Step back to check previous
            if i > 0:
                i -= 1
        else:
            i += 1

    # Expand blocks back to original size
    expanded: list[float] = []
    for i in range(len(result)):
        expanded.extend([result[i]] * block_size[i])
    return expanded


class WeatherPredictionModel(PredictionModel):
    """Probability model for weather binary contracts.

    Computes P(temp > threshold) or P(temp < threshold) from
    bias-corrected GFS forecasts, assuming normally distributed
    forecast errors.
    """

    def __init__(
        self,
        *,
        bias_corrector: BiasCorrector | None = None,
        model_dir: str = "",
        skip_same_day: bool = True,
        max_forecast_disagreement_f: float = 5.0,
        unreliable_cities: set[str] | None = None,
        min_model_confidence: float = 0.15,
        xgb_weight: float = 0.6,
        cdf_weight: float = 0.4,
    ) -> None:
        self._bias = bias_corrector or BiasCorrector()
        self._model_dir = model_dir
        self._skip_same_day = skip_same_day
        self._max_disagreement = max_forecast_disagreement_f
        self._unreliable = unreliable_cities or DEFAULT_UNRELIABLE_CITIES
        self._min_confidence = min_model_confidence
        self._bayesian_expert: Any = None
        # Predict-time feature cache so the settlement subscriber can recover the
        # forecast temperature it used (the `predicted` arg to the conjugate bias
        # update). Keyed by contract_id → (monotonic_ts, features). TTL is wide
        # because weather contracts settle ~1-2 days out. Mirrors the economics
        # model's cache. In-memory only — a restart drops it (subscriber no-ops
        # on cache miss, by design).
        self._prediction_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._cache_ttl_seconds: float = 72 * 3600.0

        # W-c batch seam (mirrors crypto #1352): per-event coherent (PAVA'd)
        # canonical-probability ladder, memoized so the FIRST contract of an
        # event builds it and every sibling reads its own value out. Keyed on
        # (city, date, metric, rounded corrected_temp, rounded sigma) — the
        # event-level snapshot params — so a mid-cycle forecast refresh mints a
        # fresh ladder rather than reading a stale one. Bounded LRU.
        from collections import OrderedDict as _OrderedDict

        # The 7th element is the threshold tuple: `predict_full` prices the SAME event at
        # two different point sets (the contract strikes, and the partition's cuts), and
        # without it in the key the second would read the first's ladder.
        self._ladder_memo: _OrderedDict[
            tuple[str, str, str, float, float, int, tuple[float, ...]], dict[float, float]
        ] = _OrderedDict()
        self._ladder_memo_max = 256

        # What the BOOK acted on: {event+snapshot -> {contract strike: cell probability}}.
        # `_ladder_memo` cannot serve this. It holds SURVIVAL values, and since the cell
        # rewrite it holds two entries per event — one keyed by the contract strikes, one
        # by the partition's half-integer CUTS — whose keys differ only in their last
        # element. The baseline recorder collapses memo keys on (city, date, metric) and
        # takes the last writer, which is the cut ladder, then looks up contract strike
        # 70.5 in a grid of {69.5, 71.5, ...} and finds nothing. Every observation came
        # back None and the measurement pass went silently dark.
        #
        # Keyed on the 6-tuple the recorder already reads, with no seventh element, so the
        # two cannot collide again.
        self._cell_memo: _OrderedDict[
            tuple[str, str, str, float, float, int], dict[float, float]
        ] = _OrderedDict()

        # XGBoost ensemble (loaded from model_dir if present)
        self._xgb_model: Any = None
        self._xgb_features: list[str] | None = None
        self._feature_extractor: Any = None
        self._venn_abers: Any = None
        self._beta_cal: Any = None
        self._xgb_weight = xgb_weight
        self._cdf_weight = cdf_weight

        # Learned precipitation parameters (sigma_ln per season/type)
        self._precip_params: dict[str, float] = {}

        # Phase B #22 / audit F3: predict-time drift guard.
        self._feature_schema: Any | None = None
        self._schema_warn_seen: set[str] = set()

        # Seasonal XGBoost/CDF blend weights: override defaults per season.
        # Winter: XGBoost more dominant (temperature inversion patterns).
        # Summer: CDF competitive (simpler high-pressure forecast skill).
        self._seasonal_weights: dict[str, tuple[float, float]] = {
            "winter": (0.70, 0.30),
            "spring": (0.60, 0.40),
            "summer": (0.55, 0.45),
            "fall": (0.60, 0.40),
        }

        # Try to load saved bias corrections
        if model_dir:
            bias_path = Path(model_dir) / "bias_corrections.json"
            self._bias.load(bias_path)
            self._load_precip_params()
            self._load_xgb_model()
            self._load_bayesian_expert()

    def _load_precip_params(self) -> None:
        """Load learned precip sigma parameters from model_dir if available."""
        if not self._model_dir:
            return
        params_path = Path(self._model_dir) / "precip_params.json"
        if not params_path.exists():
            return
        try:
            self._precip_params = json.loads(params_path.read_text())
            logger.info("Loaded precip params from %s", params_path)
        except (json.JSONDecodeError, TypeError):
            logger.warning("Failed to load precip_params.json", exc_info=True)

    def _load_xgb_model(self) -> None:
        """Load XGBoost model artifacts from model_dir if available.

        Loads xgb_model.json, feature_names.json, and optional calibrators
        (venn_abers.json, beta_cal.json). No-op if artifacts don't exist,
        so v1 model directories (bias-only) keep working.
        """
        if not self._model_dir:
            return

        model_path = Path(self._model_dir)
        xgb_path = model_path / "xgb_model.json"
        if not xgb_path.exists():
            return

        try:
            import xgboost as xgb
        except ImportError:
            logger.warning("xgboost not installed — XGBoost ensemble disabled")
            return

        try:
            self._xgb_model = xgb.XGBClassifier()
            self._xgb_model.load_model(str(xgb_path))

            with open(model_path / "feature_names.json") as f:
                self._xgb_features = json.load(f)

            from sibyl.domains.weather.feature_extractor import (
                WeatherFeatureExtractor,
            )

            self._feature_extractor = WeatherFeatureExtractor(
                bias_corrector=self._bias,
            )

            # Load Venn-ABERS calibrator if available
            venn_path = model_path / "venn_abers.json"
            if venn_path.exists():
                from sibyl.learning.venn_abers import VennAbersCalibrator

                self._venn_abers = VennAbersCalibrator.load(venn_path)

            # Load beta calibrator if available
            beta_path = model_path / "beta_cal.json"
            if beta_path.exists():
                from sibyl.learning.beta_calibration import BetaCalibrator

                self._beta_cal = BetaCalibrator.load(beta_path)

            # Load per-model feature_schema.json (predict-time drift guard).
            try:
                from sibyl.models.feature_schema import read_feature_schema

                self._feature_schema = read_feature_schema(model_path)
            except Exception:  # noqa: BLE001
                logger.debug("read_feature_schema failed for %s", model_path, exc_info=True)
                self._feature_schema = None

            logger.info(
                "Loaded weather XGBoost from %s (%d features)",
                xgb_path,
                len(self._xgb_features or []),
            )
        except Exception:
            logger.warning("Failed to load weather XGBoost model", exc_info=True)
            self._xgb_model = None
            self._xgb_features = None
            self._feature_schema = None

    def _load_bayesian_expert(self) -> None:
        """Load Bayesian expert from model_dir/bayesian/ if available."""
        if not self._model_dir:
            return
        bayesian_dir = Path(self._model_dir) / "bayesian"
        if not (bayesian_dir / "posterior.json").exists():
            return
        try:
            from sibyl.domains.weather.bayesian_expert import (
                WeatherBayesianExpert,
            )

            self._bayesian_expert = WeatherBayesianExpert.load(bayesian_dir)
            logger.info("Loaded weather Bayesian expert from %s", bayesian_dir)
        except Exception:
            logger.warning("Failed to load weather Bayesian expert", exc_info=True)

    def _get_seasonal_blend(self, target_date: str) -> tuple[float, float]:
        """Return (xgb_weight, cdf_weight) for the given date's season.

        Winter favors XGBoost (temperature inversions, storm patterns),
        summer favors CDF (high-pressure-dominated, simpler forecast skill).
        """
        try:
            from sibyl.domains.weather.data.bias_correction import _get_season

            season = _get_season(target_date)
            if season in self._seasonal_weights:
                return self._seasonal_weights[season]
        except Exception:
            pass
        return (self._xgb_weight, self._cdf_weight)

    def cache_features(self, contract_id: str, features: dict[str, Any]) -> None:
        """Cache predict-time features for later settlement-time recovery.

        Stores the forecast temperature (and contract_type/city/season) so the
        WeatherBayesianUpdateSubscriber can recover the `predicted` value for the
        conjugate bias update when the contract settles. Monotonic-clock stamped.
        """
        self._prediction_cache[contract_id] = (time.monotonic(), dict(features))

    def get_cached_features(self, contract_id: str) -> dict[str, Any] | None:
        """Return cached predict-time features, or None if absent/expired."""
        entry = self._prediction_cache.get(contract_id)
        if entry is None:
            return None
        ts, features = entry
        if time.monotonic() - ts > self._cache_ttl_seconds:
            del self._prediction_cache[contract_id]
            return None
        return features

    def predict_full(
        self,
        contract_id: str,
        metadata: ContractMetadata,
        **context: Any,
    ) -> dict[str, Any]:
        """Produce full prediction with confidence and details.

        `metadata.extra["contract_geometry"]` says WHICH EVENT a temperature contract
        settles on, because the answer is a property of the venue, not of the ticker. It is
        stamped where the contract is minted (a threshold venue's scanner), so no caller
        has to remember a keyword, and an absent stamp means a Kalshi partition:

            "partition"  (default) Kalshi. The event's strikes partition the integer
                         temperatures and `probability` is this contract's CELL mass;
                         refuses (`cell_unplaceable`) without the event's ladder.
            "threshold"  A venue whose contract is a single threshold on the metric's
                         canonical side — P(high > t) for daily_high, P(low < t) for
                         daily_low. Same direction and same interior values this model
                         emitted for a `T` leg before the partition change, but NOT
                         floored at [0.01, 0.99]: at the extremes it now says 0.0003
                         where the old output said 0.01. The caller asserts the venue
                         settles on that event; the model cannot check it. Refuses
                         (`probability_out_of_range`) a value outside [0, 1].

        Anything else refuses (`unknown_contract_geometry`). Precipitation, snowfall and
        wind contracts are threshold sub-models either way.

        Context may include:
            forecast_high_f: Pre-fetched GFS forecast high
            forecast_low_f: Pre-fetched GFS forecast low
            forecast_date: Date the forecast was issued

        Returns dict with:
            probability: float (0-1)
            confidence: float (0-1)
            corrected_temp: float (bias-corrected forecast)
            sigma: float (forecast uncertainty)
            model_type: "weather_gfs_bias_corrected"
        """
        city = metadata.extra.get("city", "")
        target_date = metadata.extra.get("target_date", "")
        threshold = metadata.extra.get("threshold")
        contract_type = metadata.contract_type

        contract_geometry = metadata.extra.get("contract_geometry", "partition")
        if contract_geometry not in ("partition", "threshold"):
            return self._no_prediction("unknown_contract_geometry")

        # Validate inputs
        if threshold is None or not city or not target_date:
            return self._no_prediction("missing_metadata")

        # Unreliable city filter
        if city.upper() in self._unreliable:
            return self._no_prediction("unreliable_city")

        # Route to precipitation/snowfall sub-models
        if contract_type == "snowfall":
            return self._predict_snowfall(
                city,
                target_date,
                float(threshold),
                context,
            )
        if contract_type == "precipitation":
            return self._predict_precipitation(
                city,
                target_date,
                float(threshold),
                context,
            )
        if contract_type == "wind_speed":
            return self._predict_wind(
                city,
                target_date,
                float(threshold),
                context,
            )

        # Get forecast temperature
        if contract_type == "daily_high":
            forecast_temp = context.get("forecast_high_f")
        elif contract_type == "daily_low":
            forecast_temp = context.get("forecast_low_f")
        else:
            return self._no_prediction("unknown_contract_type")

        if forecast_temp is None:
            return self._no_prediction("no_forecast_data")

        # Cache the forecast temp for the settlement-time bias update (only the
        # temperature contract types have a meaningful residual).
        from sibyl.domains.weather.data.bias_correction import _get_season

        self.cache_features(
            contract_id,
            {
                "forecast_temp": float(forecast_temp),
                "contract_type": contract_type,
                "city": city,
                "season": _get_season(str(target_date)),
            },
        )

        # Apply bias correction
        corrected_temp, sigma = self._bias.correct(
            city,
            forecast_temp,
            target_date=target_date,
        )

        if sigma <= 0:
            sigma = 3.5  # Fallback

        # Override with ensemble std if available (day-specific, better than seasonal)
        ensemble = context.get("ensemble")
        if ensemble is not None:
            ens_std = getattr(ensemble, "temp_high_std", None)
            if contract_type == "daily_low":
                ens_std = getattr(ensemble, "temp_low_std", None)
            if ens_std is not None and math.isfinite(ens_std) and ens_std > 0:
                sigma = max(ens_std, 1.5)  # Floor at 1.5°F

        if contract_type not in ("daily_high", "daily_low"):
            return self._no_prediction("unsupported_type")

        # The Bayesian blend is threshold-INDEPENDENT (features: forecast_temp,
        # city, season) and the seasonal blend weights are event-level, so
        # compute both once here — the sibling-ladder builder reuses them for
        # every strike without re-invoking the expert per threshold.
        bayesian_prob = self._bayesian_prob(city, target_date, float(forecast_temp))
        seasonal_blend = self._get_seasonal_blend(target_date)

        # Own-threshold canonical (pre direction-flip) probability via the SAME
        # blend the coherent-ladder builder runs per sibling strike.
        probability, xgb_prob = self._canonical_probability(
            contract_type=contract_type,
            threshold=float(threshold),
            corrected_temp=corrected_temp,
            sigma=sigma,
            forecast_temp=float(forecast_temp),
            city=city,
            target_date=target_date,
            context=context,
            bayesian_prob=bayesian_prob,
            seasonal_blend=seasonal_blend,
        )
        if xgb_prob is not None and bayesian_prob is not None:
            model_type = "weather_gfs+xgboost+bayesian"
        elif xgb_prob is not None:
            model_type = "weather_gfs+xgboost"
        elif bayesian_prob is not None:
            model_type = "weather_gfs+bayesian"
        else:
            model_type = "weather_gfs_bias_corrected"

        # W-c batch seam: if this event's full strike ladder is registered
        # (weather.ladder_cache, populated by the trader before the predict
        # loop), serve THIS threshold's canonical probability from the ONE
        # PAVA-coherent ladder built + memoized across all sibling strikes, so
        # the recorded exceedance ladder is monotone and the CRPS scoreboard
        # stops dropping the event. Unregistered event → None → the per-contract
        # value above stands (behaviour-identical to before the seam).
        coherent = self._coherent_ladder_probability(
            city=city,
            target_date=target_date,
            contract_type=contract_type,
            threshold=float(threshold),
            corrected_temp=corrected_temp,
            sigma=sigma,
            forecast_temp=float(forecast_temp),
            context=context,
            bayesian_prob=bayesian_prob,
            seasonal_blend=seasonal_blend,
        )
        if coherent is not None:
            probability = coherent

        if contract_geometry == "threshold":
            # The metric-canonical value IS this contract's probability on a threshold
            # venue, so the partition below does not apply — and without this branch a
            # caller that never registers a ladder (there is no partition to register)
            # got `cell_unplaceable` for every temperature contract, silently.
            # The partition path refuses a bad survival pair; this value needs the same
            # check, because nothing upstream clamps it: `_canonical_probability` is a raw
            # convex blend, in [0, 1] only while every component is. (NaN fails `<=`.)
            if not 0.0 <= probability <= 1.0:
                logger.warning(
                    "weather: threshold probability %r outside [0, 1] for %s",
                    probability,
                    contract_id,
                )
                return self._no_prediction("probability_out_of_range")
            return self._assemble_prediction(
                probability=probability,
                sigma=sigma,
                city=city,
                target_date=target_date,
                context=context,
                corrected_temp=corrected_temp,
                forecast_temp=forecast_temp,
                threshold=threshold,
                contract_type=contract_type,
                model_type=model_type,
                xgb_prob=xgb_prob,
                bayesian_prob=bayesian_prob,
            )

        # ── The contract's CELL, read from the venue's partition ────────────────────
        #
        # `probability` is the metric-canonical SURVIVAL value S(t) = P(high > t). That is
        # the right answer for exactly one contract shape — the `greater` top tail — and
        # wrong for the other two. A Kalshi weather event partitions INTEGER temperatures
        # (docs/VENUE_FACTS.md, fetched 2026-09-18), so a cell is a DIFFERENCE of S at its
        # two cuts::
        #
        #     less 70    -> Y <= 69     P = 1 - S(69.5)
        #     [70, 71]                  P = S(69.5) - S(71.5)
        #     [72, 73]                  P = S(71.5) - S(73.5)
        #     greater 77 -> Y >= 78     P = S(77.5)
        #
        # which telescopes to 1 for any monotone S. The letter reading this replaces
        # priced `B76.5` as `1 - S(76.5)` = P(high <= 76.5), which on a 60F forecast is
        # 0.99 — a 76-to-77-degree bracket at near certainty on a 60-degree day. Measured
        # on the production ledger, the six cells of one event summed to a MEDIAN of 3.459
        # and not one of 315 events totalled 1, which is what a survival function stored
        # where cell masses were expected looks like.
        #
        # The earlier `T`/`B` flip (removed here) was a partial fix from the same family:
        # it corrected `B` legs from P(high>t) to P(high<=t), which is right if `B` means
        # "below". It does not — `B{x}.5` is the interval [x, x+1].
        cuts = None
        strikes: list[float] | None = None
        try:
            from sibyl.domains.weather import ladder_cache
            from sibyl.domains.weather.parser import cell_cut_points

            strikes = ladder_cache.get(city, target_date, contract_type)
            if strikes:
                cuts = cell_cut_points(float(threshold), strikes)
        except Exception:  # noqa: BLE001 — never raise on the predict hot path
            logger.warning("weather: cell placement failed for %s", contract_id, exc_info=True)
            cuts = None

        if cuts is None or not strikes:
            # Without the event's ladder this contract's cell cannot be placed, and the
            # canonical survival value is NOT its probability. Refusing costs a trade;
            # emitting it prices a different event, which is the defect being removed.
            # (`cuts` is only non-None when `strikes` was truthy, so the second clause is
            # a narrowing for the reader and the type checker, not a new condition.)
            return self._no_prediction("cell_unplaceable")

        lo_cut, hi_cut = cuts

        # Abstain when the forecast sits within 2°F of a cell boundary. NWS (our source)
        # and Kalshi's settlement source (TWC at CLIMDW/CLIDEN/CLILAX/CLIMIA) disagree by
        # 1-2°F near edges; parser.py:278-282 measures a 17.6% per-contract error rate in
        # that zone. A NO position on a `between` bracket entered 0.7°F above its upper cut
        # becomes a full loss when the settlement station reads 1.5°F lower.
        _NEAR_EDGE_F = 2.0
        _fc = float(corrected_temp)
        if lo_cut is not None and abs(_fc - lo_cut) < _NEAR_EDGE_F:
            return self._no_prediction("near_edge_station_risk")
        if hi_cut is not None and abs(_fc - hi_cut) < _NEAR_EDGE_F:
            return self._no_prediction("near_edge_station_risk")

        # The survival values come from ONE PAVA-pooled ladder built over the event's
        # cuts, memoized per (event, snapshot) — the same seam the strike ladder used,
        # moved to the points the cells are actually bounded by. Pooling matters here:
        # without it a non-monotone pair between two cuts yields a NEGATIVE cell mass.
        from sibyl.domains.weather.parser import event_cut_points

        all_cuts = event_cut_points(strikes) or []

        # `_canonical_probability` returns the METRIC's canonical side, and the two
        # metrics face opposite ways:
        #
        #     daily_high -> P(high > t)   DECREASING   already a survival function
        #     daily_low  -> P(low  < t)   INCREASING   a CDF
        #
        # The cell arithmetic below (`s_lo - s_hi`, outer values 1 and 0) is only valid
        # for a survival function, so daily_low is complemented to one here rather than
        # having a second set of formulas. Without it both daily_low tails came out
        # INVERTED and every interval refused as `non_monotone_survival` — an increasing
        # ladder trips the monotonicity check by construction, so the guard fired on the
        # representation rather than on any defect in the forecast.
        is_cdf = contract_type == "daily_low"

        def _survival(at: float) -> float:
            pooled = self._coherent_ladder_probability(
                city=city,
                target_date=target_date,
                contract_type=contract_type,
                threshold=at,
                corrected_temp=corrected_temp,
                sigma=sigma,
                forecast_temp=float(forecast_temp),
                context=context,
                bayesian_prob=bayesian_prob,
                seasonal_blend=seasonal_blend,
                thresholds_override=all_cuts or None,
            )
            if pooled is not None:
                return 1.0 - float(pooled) if is_cdf else float(pooled)
            value, _xgb = self._canonical_probability(
                contract_type=contract_type,
                threshold=at,
                corrected_temp=corrected_temp,
                sigma=sigma,
                forecast_temp=float(forecast_temp),
                city=city,
                target_date=target_date,
                context=context,
                bayesian_prob=bayesian_prob,
                seasonal_blend=seasonal_blend,
            )
            return 1.0 - float(value) if is_cdf else float(value)

        s_lo = 1.0 if lo_cut is None else _survival(lo_cut)
        s_hi = 0.0 if hi_cut is None else _survival(hi_cut)
        # Three guards, most basic first: a value must be a number before it can be a
        # probability, and a probability before its ORDER against another says anything.
        #
        # 1. A non-finite survival is model corruption, not a 50/50. Mapping NaN to 0.5 and
        #    then attaching the normally-computed confidence produces a CONFIDENT coin flip
        #    — the one shape that reads as an opinion while carrying none.
        if not (math.isfinite(s_lo) and math.isfinite(s_hi)):
            logger.warning(
                "weather: non-finite survival for %s (S(%s)=%r, S(%s)=%r)",
                contract_id,
                lo_cut,
                s_lo,
                hi_cut,
                s_hi,
            )
            return self._no_prediction("non_finite_survival")
        # 2. `clamp=False` removed ALL bounds on the pooled ladder, not only the
        #    [0.01, 0.99] floor, and nothing upstream clamps either: `_canonical_probability`
        #    returns a raw convex blend of the CDF, XGBoost and Bayesian components, inside
        #    [0, 1] only while every component is. `S(71.5)=1.2, S(73.5)=1.1` is finite and
        #    non-increasing, and its difference is a plausible 0.1 computed from two numbers
        #    that are not probabilities.
        if not (0.0 <= s_lo <= 1.0 and 0.0 <= s_hi <= 1.0):
            logger.warning(
                "weather: survival outside [0, 1] for %s (S(%s)=%r, S(%s)=%r)",
                contract_id,
                lo_cut,
                s_lo,
                hi_cut,
                s_hi,
            )
            return self._no_prediction("survival_out_of_range")
        # 3. S must be non-increasing. A rising pair makes the cell mass NEGATIVE, and
        #    clamping it to zero would hide a real defect in the blend rather than report it.
        if s_lo < s_hi - 1e-9:
            logger.warning(
                "weather: non-monotone survival for %s (S(%s)=%.4f < S(%s)=%.4f)",
                contract_id,
                lo_cut,
                s_lo,
                hi_cut,
                s_hi,
            )
            return self._no_prediction("non_monotone_survival")
        # The cell is bounded to [0, 1], NOT to the house [0.01, 0.99]. That floor exists so
        # a binary contract's YES probability never reaches 0 or 1 (Kelly sizing, log terms),
        # and applying it per CELL injects up to n_cells x 0.01 of phantom mass: the six cells
        # of a confident forecast summed to 1.04, which the scorer's partition check then
        # refuses. A cell being near zero is information — a 95F forecast really does put
        # almost nothing on the 70-to-71 bracket.
        #
        # Both endpoints are in [0, 1] and `s_lo >= s_hi - 1e-9`, so the difference is in
        # [-1e-9, 1]: `max` absorbs only the monotone guard's float tolerance. It is not a
        # clamp — there is nothing left above 1 or meaningfully below 0 for it to hide.
        probability = max(0.0, s_lo - s_hi)

        # NOTE: no `_safe_clamp` here. The cell probability above is already bounded to
        # [0, 1] and must NOT be floored at 0.01 — see the comment there. Re-clamping
        # would restore the phantom mass this path exists to remove.

        # Publish the CELL for the baseline recorder, so it measures the number the book
        # acted on rather than re-deriving one. Fail-soft: a memo write must never cost a
        # prediction.
        try:
            from sibyl.domains.weather import ladder_cache as _lc

            cell_key = (
                city.upper(),
                str(target_date),
                str(contract_type),
                round(float(corrected_temp), 2),
                round(float(sigma), 3),
                _lc.generation(),
            )
            bucket = self._cell_memo.get(cell_key)
            if bucket is None:
                bucket = self._cell_memo[cell_key] = {}
                while len(self._cell_memo) > self._ladder_memo_max:
                    self._cell_memo.popitem(last=False)
            bucket[float(threshold)] = float(probability)
            self._cell_memo.move_to_end(cell_key)
        except Exception:  # noqa: BLE001 — never raise on the predict hot path
            logger.debug("weather: cell memo write failed for %s", contract_id, exc_info=True)

        result = self._assemble_prediction(
            probability=probability,
            sigma=sigma,
            city=city,
            target_date=target_date,
            context=context,
            corrected_temp=corrected_temp,
            forecast_temp=forecast_temp,
            threshold=threshold,
            contract_type=contract_type,
            model_type=model_type,
            xgb_prob=xgb_prob,
            bayesian_prob=bayesian_prob,
        )
        # prob_convention (migration 071): THIS return, and only this one, is traced to be
        # P(YES) of the contract asked about. The value is the mass of the cell the venue's
        # partition places the contract in, the event it settles on (MEASUREMENT_TABLE.md,
        # weather rows after 207ccb271). The threshold path above is NOT attested: its own
        # docstring says the caller asserts the event and the model cannot check it.
        result[YES_PROB_ATTESTED_BY_KEY] = "weather.partition_cell_mass"
        return result

    def _assemble_prediction(
        self,
        *,
        probability: float,
        sigma: float,
        city: str,
        target_date: str,
        context: dict[str, Any],
        corrected_temp: float,
        forecast_temp: Any,
        threshold: Any,
        contract_type: str,
        model_type: str,
        xgb_prob: float | None,
        bayesian_prob: float | None,
    ) -> dict[str, Any]:
        """Confidence and the result dict for a temperature contract, whatever its geometry."""
        # Confidence scales with:
        # 1. Forecast horizon (implicit in sigma)
        # 2. Distance from 50/50 (extreme predictions = more confident)
        # 3. Number of bias observations
        from sibyl.domains.weather.data.bias_correction import _get_season as _gs

        city_bias = self._bias._biases.get(city.upper(), {})
        season_bias = city_bias.get(_gs(target_date))
        n_obs = season_bias.n_observations if season_bias else 0

        confidence = self._compute_confidence(probability, sigma, n_obs)

        # Horizon-dependent confidence scaling: GFS skill degrades with lead time
        forecast_date_str = context.get("forecast_date", "")
        if forecast_date_str and target_date:
            try:
                from datetime import date as _date

                fd = _date.fromisoformat(forecast_date_str)
                td = _date.fromisoformat(target_date)
                days_ahead = (td - fd).days
                if days_ahead > 0:
                    horizon_factor = max(0.3, 1.0 - 0.1 * days_ahead)
                    confidence *= horizon_factor
            except (ValueError, TypeError):
                pass

        result: dict[str, Any] = {
            "probability": probability,
            "confidence": confidence,
            "corrected_temp": corrected_temp,
            "raw_forecast": forecast_temp,
            "sigma": sigma,
            "threshold": threshold,
            "city": city,
            "contract_type": contract_type,
            "bias_n_observations": n_obs,
            "model_type": model_type,
        }
        if xgb_prob is not None:
            result["xgb_prob"] = xgb_prob
        if bayesian_prob is not None:
            result["bayesian_prob"] = bayesian_prob
        return result

    def _predict_xgb(
        self,
        *,
        city: str,
        target_date: str,
        threshold: float,
        forecast_temp: float,
        contract_type: str,
        context: dict[str, Any],
    ) -> float | None:
        """Get XGBoost probability, calibrated if calibrators are loaded.

        Returns None if prediction fails or features can't be extracted.
        """
        from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData

        is_low = contract_type == "daily_low"
        offset = threshold - forecast_temp

        forecast = ForecastData(
            city=city,
            target_date=target_date,
            forecast_high_f=context.get("forecast_high_f"),
            forecast_low_f=context.get("forecast_low_f"),
            forecast_date=context.get("forecast_date", ""),
            wind_speed_max_mph=context.get("wind_speed_max_mph"),
            wind_gusts_max_mph=context.get("wind_gusts_max_mph"),
            wind_direction_dominant_deg=context.get("wind_direction_dominant_deg"),
            precip_probability_max=context.get("precip_probability_max"),
            precip_probability_mean=context.get("precip_probability_mean"),
            precip_sum_in=context.get("precip_sum_in"),
            snowfall_sum_in=context.get("snowfall_sum_in"),
            precip_hours=context.get("precip_hours"),
            apparent_temp_max_f=context.get("apparent_temp_max_f"),
            apparent_temp_min_f=context.get("apparent_temp_min_f"),
            sunshine_duration_s=context.get("sunshine_duration_s"),
            daylight_duration_s=context.get("daylight_duration_s"),
            shortwave_radiation_sum_mj=context.get("shortwave_radiation_sum_mj"),
            et0_evapotranspiration_mm=context.get("et0_evapotranspiration_mm"),
        )

        features = self._feature_extractor.extract(
            forecast,
            target_date=target_date,
            forecast_date=context.get("forecast_date", ""),
            is_low_contract=is_low,
            threshold_offset=offset,
            ensemble=context.get("ensemble"),
            ecmwf=context.get("ecmwf"),
            hrrr=context.get("hrrr"),
        )

        # Phase B #22 / audit F3: predict-time feature_schema drift guard.
        if self._feature_schema is not None and features:
            from sibyl.models.feature_schema import FeatureSchemaError

            try:
                self._feature_schema.validate(features, allow_unknown=True)
            except FeatureSchemaError as exc:
                fingerprint = str(exc)
                if fingerprint not in self._schema_warn_seen:
                    self._schema_warn_seen.add(fingerprint)
                    logger.warning(
                        "feature_schema drift in weather model %s: %s",
                        self._model_dir,
                        exc,
                    )

        import numpy as np

        feature_names = self._xgb_features or list(features.keys())
        X = np.array([[features.get(f, float("nan")) for f in feature_names]])

        prob = float(self._xgb_model.predict_proba(X)[0, 1])

        # Apply Venn-ABERS calibration if available (interval only, not point replacement)
        if self._venn_abers is not None:
            try:
                prob_lower, prob_upper = self._venn_abers.predict_interval(prob)
                # Use midpoint of Venn-ABERS interval as calibrated estimate,
                # not the upper bound which would systematically bias upward.
                prob = (prob_lower + prob_upper) / 2.0
            except Exception:
                logger.warning(
                    "weather Venn-ABERS calibration failed; using uncalibrated prob",
                    exc_info=True,
                )

        # Apply beta calibration if available
        if self._beta_cal is not None:
            try:
                prob = self._beta_cal.transform(prob)
            except Exception:
                logger.warning(
                    "weather beta calibration failed; using uncalibrated prob",
                    exc_info=True,
                )

        # For daily_low, XGBoost predicts P(actual > threshold).
        # Contract asks P(actual < threshold), so flip.
        if is_low:
            prob = 1.0 - prob

        return prob

    def _predict_xgb_precip(
        self,
        *,
        city: str,
        target_date: str,
        threshold: float,
        forecast_amount: float,
        contract_type: str,
        context: dict[str, Any],
    ) -> float | None:
        """Get XGBoost probability for a precip/snow contract.

        Returns None if XGBoost model is not loaded or prediction fails.
        """
        if self._xgb_model is None:
            return None

        from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData

        offset = threshold - forecast_amount

        forecast = ForecastData(
            city=city,
            target_date=target_date,
            forecast_high_f=context.get("forecast_high_f"),
            forecast_low_f=context.get("forecast_low_f"),
            forecast_date=context.get("forecast_date", ""),
            wind_speed_max_mph=context.get("wind_speed_max_mph"),
            wind_gusts_max_mph=context.get("wind_gusts_max_mph"),
            wind_direction_dominant_deg=context.get("wind_direction_dominant_deg"),
            precip_probability_max=context.get("precip_probability_max"),
            precip_probability_mean=context.get("precip_probability_mean"),
            precip_sum_in=context.get("precip_sum_in"),
            snowfall_sum_in=context.get("snowfall_sum_in"),
            precip_hours=context.get("precip_hours"),
            apparent_temp_max_f=context.get("apparent_temp_max_f"),
            apparent_temp_min_f=context.get("apparent_temp_min_f"),
            sunshine_duration_s=context.get("sunshine_duration_s"),
            daylight_duration_s=context.get("daylight_duration_s"),
            shortwave_radiation_sum_mj=context.get("shortwave_radiation_sum_mj"),
            et0_evapotranspiration_mm=context.get("et0_evapotranspiration_mm"),
        )

        features = self._feature_extractor.extract(
            forecast,
            target_date=target_date,
            forecast_date=context.get("forecast_date", ""),
            is_precip_contract=(contract_type == "precipitation"),
            is_snow_contract=(contract_type == "snowfall"),
            precip_threshold_offset=offset,
            ensemble=context.get("ensemble"),
            ecmwf=context.get("ecmwf"),
            hrrr=context.get("hrrr"),
        )

        try:
            import numpy as np

            feature_names = self._xgb_features or list(features.keys())
            X = np.array([[features.get(f, float("nan")) for f in feature_names]])
            prob = float(self._xgb_model.predict_proba(X)[0, 1])
            return _safe_clamp(prob)
        except Exception:
            logger.warning(
                "XGB precip predict_proba failed; reverting to log-normal-only blend",
                exc_info=True,
            )
            return None

    def _predict_snowfall(
        self,
        city: str,
        target_date: str,
        threshold: float,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        """Predict P(snowfall > threshold) using zero-inflated log-normal.

        When XGBoost model is available, blends XGBoost and log-normal
        predictions (40/60 — log-normal is the domain expert).
        """
        snowfall_in = context.get("snowfall_sum_in")
        forecast_high = context.get("forecast_high_f")

        if snowfall_in is None:
            return self._no_prediction("no_snowfall_forecast")

        # Smooth logistic temperature gate (replaces hard 38°F cutoff)
        if forecast_high is not None:
            midpoint = _SNOW_MIDPOINT_F.get(city.upper(), _DEFAULT_SNOW_MIDPOINT_F)
            p_zero = _snow_p_zero_from_temp(forecast_high, midpoint)
        else:
            # Use precip probability if available, else derive from forecast
            precip_prob = context.get("precip_probability_max")
            if precip_prob is not None:
                p_zero = 1.0 - precip_prob / 100.0
            else:
                p_zero = 0.3 if snowfall_in > 0 else 0.8

        # Use learned sigma if available, else fallback
        snow_sigma = self._precip_params.get("snow_sigma_ln", 0.9)

        probability = _precip_probability(
            threshold,
            snowfall_in,
            p_zero,
            sigma_ln=snow_sigma,
        )
        model_type = "weather_snow_lognormal"

        # XGBoost blend if model is loaded
        xgb_prob = self._predict_xgb_precip(
            city=city,
            target_date=target_date,
            threshold=threshold,
            forecast_amount=snowfall_in,
            contract_type="snowfall",
            context=context,
        )
        if xgb_prob is not None:
            probability = 0.6 * probability + 0.4 * xgb_prob
            model_type = "weather_snow_xgb_blend"

        return {
            "probability": probability,
            "confidence": 0.4,  # Lower confidence for precip models
            "forecast_snowfall_in": snowfall_in,
            "threshold": threshold,
            "city": city,
            "contract_type": "snowfall",
            "p_zero": p_zero,
            "model_type": model_type,
        }

    def _predict_precipitation(
        self,
        city: str,
        target_date: str,
        threshold: float,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        """Predict P(precipitation > threshold) using zero-inflated log-normal.

        When XGBoost model is available, blends XGBoost and log-normal
        predictions (40/60 — log-normal is the domain expert).
        """
        precip_in = context.get("precip_sum_in")
        precip_prob = context.get("precip_probability_max")

        if precip_in is None:
            return self._no_prediction("no_precip_forecast")

        # p_zero from Open-Meteo's precipitation_probability_max
        if precip_prob is not None:
            p_zero = 1.0 - precip_prob / 100.0
        else:
            p_zero = 0.3 if precip_in > 0 else 0.8

        rain_sigma = self._precip_params.get("rain_sigma_ln", 0.8)

        probability = _precip_probability(
            threshold,
            precip_in,
            p_zero,
            sigma_ln=rain_sigma,
        )
        model_type = "weather_precip_lognormal"

        # XGBoost blend if model is loaded
        xgb_prob = self._predict_xgb_precip(
            city=city,
            target_date=target_date,
            threshold=threshold,
            forecast_amount=precip_in,
            contract_type="precipitation",
            context=context,
        )
        if xgb_prob is not None:
            probability = 0.6 * probability + 0.4 * xgb_prob
            model_type = "weather_precip_xgb_blend"

        return {
            "probability": probability,
            "confidence": 0.4,
            "forecast_precip_in": precip_in,
            "threshold": threshold,
            "city": city,
            "contract_type": "precipitation",
            "p_zero": p_zero,
            "model_type": model_type,
        }

    def _predict_wind(
        self,
        city: str,
        target_date: str,
        threshold: float,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        """Predict P(wind_speed > threshold) using Weibull CDF.

        The Weibull distribution is the standard model for wind speed.
        Shape k≈2 (Rayleigh) is typical for mid-latitude surface winds.
        Scale λ derived from GFS max wind speed forecast.

        P(X > threshold) = exp(-(threshold/λ)^k)
        """
        wind_max = context.get("wind_speed_max_mph")
        if wind_max is None:
            return self._no_prediction("no_wind_forecast")

        # Weibull parameters from GFS forecast
        # k=2 (Rayleigh) is standard for surface wind
        k = 2.0
        # Weather C1: wind_max is ~90th percentile, NOT the mode.
        # For Weibull k=2: P(X > x) = exp(-(x/λ)^2), so 90th pctile = λ*sqrt(-ln(0.1))
        # λ = wind_max / sqrt(ln(10)) ≈ wind_max / 1.517
        lam = max(float(wind_max), 1.0) / math.sqrt(math.log(10))

        if threshold <= 0:
            probability = 0.99
        else:
            probability = math.exp(-((threshold / lam) ** k))

        probability = max(0.01, min(0.99, probability))

        return {
            "probability": probability,
            "confidence": 0.35,  # Wind forecasts have higher uncertainty
            "forecast_wind_max_mph": wind_max,
            "threshold": threshold,
            "city": city,
            "contract_type": "wind_speed",
            "weibull_k": k,
            "weibull_lambda": round(lam, 2),
            "model_type": "weather_wind_weibull",
        }

    @staticmethod
    def _compute_confidence(
        probability: float,
        sigma: float,
        n_obs: int,
    ) -> float:
        """Compute model confidence from prediction characteristics.

        Higher confidence when:
        - Probability is far from 0.5 (clearer signal)
        - Sigma is small (precise forecast)
        - Many bias observations (well-calibrated correction)
        """
        # Distance from 50/50
        signal_strength = abs(probability - 0.5) * 2  # 0 to 1

        # Precision factor: lower sigma → higher confidence
        precision = max(0.0, 1.0 - sigma / 10.0)

        # Observation factor: more obs → higher confidence
        obs_factor = min(1.0, n_obs / 100.0) if n_obs > 0 else 0.3

        confidence = signal_strength * 0.4 + precision * 0.3 + obs_factor * 0.3
        return max(0.0, min(1.0, confidence))

    def _bayesian_prob(self, city: str, target_date: str, forecast_temp: float) -> float | None:
        """Threshold-independent Bayesian-expert probability, or None.

        Extracted from predict_full so it and the coherent-ladder builder share
        ONE expert call per event (the expert's features carry no threshold).
        """
        if self._bayesian_expert is None or not self._bayesian_expert.is_fitted:
            return None
        try:
            from sibyl.domains.weather.data.bias_correction import _get_season

            season = _get_season(str(target_date))
            bay_features = {
                "forecast_temp": float(forecast_temp),
                "city": city,
                "season": season,
            }
            self._bayesian_expert.city = city
            self._bayesian_expert.season = season
            bayes = self._bayesian_expert.predict_single(
                bay_features, self._bayesian_expert.feature_names
            )
            return None if bayes is None else float(bayes)
        except Exception:
            logger.warning("Weather Bayesian prediction failed", exc_info=True)
            return None

    def _canonical_probability(
        self,
        *,
        contract_type: str,
        threshold: float,
        corrected_temp: float,
        sigma: float,
        forecast_temp: float,
        city: str,
        target_date: str,
        context: dict[str, Any],
        bayesian_prob: float | None,
        seasonal_blend: tuple[float, float],
    ) -> tuple[float, float | None]:
        """Metric-canonical (pre direction-flip) probability at ONE threshold.

        Canonical = P(high > t) for daily_high / P(low < t) for daily_low — the
        metric-natural YES side BEFORE the contract's T/B flip. Blends the
        Gaussian CDF, the threshold-DEPENDENT XGBoost prob, and the
        threshold-INDEPENDENT Bayesian prob — byte-identical to the blend
        predict_full ran inline before this extraction. Returns
        ``(canonical_probability, xgb_prob)`` (xgb_prob echoed for the result
        dict + model_type). Called once for the own threshold and once per
        sibling threshold when building the coherent ladder.
        """
        z = (threshold - corrected_temp) / sigma
        prob = 1.0 - _normal_cdf(z) if contract_type == "daily_high" else _normal_cdf(z)

        xgb_prob: float | None = None
        if self._xgb_model is not None and self._feature_extractor is not None:
            try:
                xgb_prob = self._predict_xgb(
                    city=city,
                    target_date=target_date,
                    threshold=threshold,
                    forecast_temp=forecast_temp,
                    contract_type=contract_type,
                    context=context,
                )
                if xgb_prob is not None:
                    xw, cw = seasonal_blend
                    prob = xw * xgb_prob + cw * prob
            except Exception:
                logger.warning("Weather XGBoost prediction failed", exc_info=True)

        if bayesian_prob is not None:
            prob = 0.5 * prob + 0.5 * bayesian_prob
        return prob, xgb_prob

    def _coherent_ladder_probability(
        self,
        *,
        city: str,
        target_date: str,
        contract_type: str,
        threshold: float,
        corrected_temp: float,
        sigma: float,
        forecast_temp: float,
        context: dict[str, Any],
        bayesian_prob: float | None,
        seasonal_blend: tuple[float, float],
        thresholds_override: list[float] | None = None,
    ) -> float | None:
        """This strike's PAVA-coherent canonical probability, or None.

        ``thresholds_override`` prices the ladder at an explicit set of points instead of
        the event's registered strikes. `predict_full` passes the partition's CUTS, since
        a cell is a difference of ``S`` at its two cuts and pooling anywhere else leaves
        precisely the non-monotone pairs that make a cell mass negative.

        None (→ predict_full keeps its per-contract value, behaviour-identical
        to before the seam) when the event's ladder is unregistered or has <2
        strikes (a single strike is trivially coherent). Otherwise builds — once
        per (event, snapshot), memoized — the canonical probability at EVERY
        registered strike, runs the existing metric-aware PAVA
        (``enforce_monotonicity``), and returns this strike's coherent value.
        Fail-soft: any error returns None (fall back), never raising on the
        predict hot path.
        """
        try:
            from sibyl.domains.weather import ladder_cache

            thresholds = (
                list(thresholds_override)
                if thresholds_override is not None
                else ladder_cache.get(city, target_date, contract_type)
            )
            if not thresholds or len(thresholds) < 2:
                return None

            # generation() changes each cycle (ladder_cache.clear at rebuild), so
            # a new cycle mints a fresh key and rebuilds from THIS cycle's strikes
            # + forecast — never a stale cross-cycle read (weather corrected_temp
            # is stable across cycles within a forecast window, so it alone would
            # not invalidate the memo). corrected_temp/sigma stay in the key as
            # self-documenting snapshot params.
            key = (
                city.upper(),
                str(target_date),
                str(contract_type),
                round(float(corrected_temp), 2),
                round(float(sigma), 3),
                ladder_cache.generation(),
                tuple(round(float(t), 3) for t in thresholds),
            )
            ladder = self._ladder_memo.get(key)
            if ladder is None:
                preds: list[dict[str, Any]] = []
                for t in thresholds:
                    canonical, _ = self._canonical_probability(
                        contract_type=contract_type,
                        threshold=float(t),
                        corrected_temp=corrected_temp,
                        sigma=sigma,
                        forecast_temp=forecast_temp,
                        city=city,
                        target_date=target_date,
                        context=context,
                        bayesian_prob=bayesian_prob,
                        seasonal_blend=seasonal_blend,
                    )
                    preds.append({"threshold": float(t), "probability": canonical})
                # Metric-aware PAVA: non-increasing exceedance for daily_high,
                # non-decreasing CDF for daily_low. Mutates preds in place,
                # clamps to [0.01, 0.99].
                self.enforce_monotonicity(preds, contract_type=contract_type, clamp=False)
                ladder = {float(p["threshold"]): float(p["probability"]) for p in preds}
                self._ladder_memo[key] = ladder
                self._ladder_memo.move_to_end(key)
                while len(self._ladder_memo) > self._ladder_memo_max:
                    self._ladder_memo.popitem(last=False)
            else:
                self._ladder_memo.move_to_end(key)

            return ladder.get(float(threshold))
        except Exception:
            logger.debug(
                "weather coherent-ladder failed for %s/%s", city, target_date, exc_info=True
            )
            return None

    @staticmethod
    def enforce_monotonicity(
        predictions: list[dict[str, Any]],
        *,
        contract_type: str = "daily_high",
        clamp: bool = True,
    ) -> list[dict[str, Any]]:
        """Enforce monotonicity across thresholds for the same city/date.

        For daily_high: P(temp > 30°F) >= P(temp > 35°F) >= P(temp > 40°F).
        For daily_low: P(temp < 30°F) <= P(temp < 35°F) <= P(temp < 40°F).

        Uses Pool Adjacent Violators (PAVA) algorithm. Called at batch level
        after predicting all thresholds for a city/date, not per-prediction.

        Args:
            predictions: List of prediction dicts, each with 'threshold'
                and 'probability' keys.
            contract_type: "daily_high" or "daily_low".

        Returns:
            Same list with probabilities adjusted for monotonicity.
        """
        if len(predictions) <= 1:
            return predictions

        # Sort by threshold ascending
        indexed = sorted(enumerate(predictions), key=lambda x: x[1].get("threshold", 0))

        probs = [p["probability"] for _, p in indexed]

        # For daily_high, P should decrease as threshold increases → isotonic decreasing
        # For daily_low, P should increase as threshold increases → isotonic increasing
        if contract_type == "daily_high":
            probs = probs[::-1]  # Reverse for increasing isotonic
            probs = _pava_increasing(probs)
            probs = probs[::-1]
        else:
            probs = _pava_increasing(probs)

        for k, (orig_idx, _) in enumerate(indexed):
            # The [0.01, 0.99] floor is a TRADEABILITY guard: a binary contract's own YES
            # price must stay off 0 and 1 for Kelly sizing and log terms. It is wrong for a
            # survival curve that is an INPUT to cell masses — there it parks 0.01 of
            # probability on the far tail (a 95F forecast gave 0.01 to "at or below 69F",
            # ~0.26F of pure CRPS error). The cells telescope to 1 either way, so nothing
            # downstream catches it; the caller has to say which kind of number this is.
            value = probs[k]
            predictions[orig_idx]["probability"] = max(0.01, min(0.99, value)) if clamp else value

        return predictions

    @staticmethod
    def _no_prediction(reason: str) -> dict[str, Any]:
        """Return a REFUSAL — a declined prediction, not a neutral one.

        `should_trade=False` is the statement; `confidence=0.0` is a side effect of it.
        Both block at `PredictionQualityGate`, but on different checks: Check 1 reads
        `should_trade` and Check 2 reads the confidence floor. Only Check 1 says "the
        model declined"; Check 2 says "the model was uninformed", which is a different
        claim that happens to have the same consequence today.

        That distinction is not academic. `probability: 0.5` is a placeholder, and a
        consumer that guards with `if prediction is None` — which every weather strategy
        did — passes a dict straight through and reads 0.5 as an opinion. Against a
        contract trading at 10c that is a 40-cent edge invented out of a refusal.
        """
        return {
            "probability": 0.5,
            "confidence": 0.0,
            "should_trade": False,
            "model_type": "weather_no_prediction",
            "skip_reason": reason,
        }
