"""Weather prediction model — CDF + XGBoost ensemble forecast.

Two-layer model:
    1. CDF baseline: bias-corrected GFS normal-CDF (artifact basis required for venue targets)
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

import hashlib
import json
import logging
import math
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.domains.base import ContractMetadata, PredictionModel
from sibyl.domains.weather.data.bias_correction import BiasCorrector

logger = logging.getLogger(__name__)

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
        self._target_artifact_bases: list[dict[str, Any]] = []
        self._target_artifact_hash = ""
        self._source_bias_state: str = ""
        self._source_bias_parameters: str = ""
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
        # (city, date, metric, rounded corrected_temp, rounded sigma, generation,
        # admitted target basis) — the
        # event-level snapshot params — so a mid-cycle forecast refresh mints a
        # fresh ladder rather than reading a stale one. Bounded LRU.
        from collections import OrderedDict as _OrderedDict

        self._ladder_memo: _OrderedDict[
            tuple[str, str, str, float, float, int, str], dict[float, float]
        ] = _OrderedDict()
        self._ladder_memo_max = 256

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
            # An injected corrector is not the component attested by the files.
            if bias_corrector is None:
                self._load_target_basis()

    def _load_target_basis(self) -> None:
        """Accept explicit training provenance only for the exact artifact bundle.

        Legacy trainers emit no manifest and are deliberately ineligible for
        verified venue targets. Hashes attest bytes; all declared components must
        also load successfully before their basis can authorize this process.
        This reader never creates/relabels a manifest.
        """
        root = Path(self._model_dir)
        path = root / "weather_target_basis.json"
        components = (
            "bias_corrections.json",
            "xgb_model.json",
            "feature_names.json",
            "venn_abers.json",
            "beta_cal.json",
            "feature_schema.json",
            "bayesian/posterior.json",
        )
        try:
            raw = path.read_bytes()
            manifest = json.loads(raw)
            if manifest.get("version") not in {
                "weather_artifact_basis_v1",
                "weather_artifact_basis_v2",
            }:
                return
            actual = {
                name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                for name in components
                if (root / name).is_file()
            }
            if "bias_corrections.json" not in actual or manifest.get("artifact_sha256") != actual:
                return
            if not self._target_components_loaded(set(actual)):
                return
            bases = manifest.get("target_bases")
            if (
                not isinstance(bases, list)
                or not bases
                or not all(isinstance(b, dict) for b in bases)
            ):
                return
            if manifest["version"] == "weather_artifact_basis_v2":
                from sibyl.domains.weather.corpus import digest
                from sibyl.domains.weather.corpus_training import validated_bundle_parameters
                from sibyl.domains.weather.data.bias_correction import CityBias

                params = validated_bundle_parameters(root, manifest)
                if params is None:
                    return
                # Install from the same validated source replay. The legacy
                # loader's earlier file read may have observed different bytes.
                self._bias = BiasCorrector()
                self._bias._biases = {
                    city: {season: CityBias(**row) for season, row in seasons.items()}
                    for city, seasons in params.items()
                }
                self._source_bias_state = digest(params)
                self._source_bias_parameters = json.dumps(params, sort_keys=True)
            elif (root / "corpus.json").exists() or any(b.get("predictor_basis") for b in bases):
                # A v2 source-backed bundle cannot opt out of reproduction by
                # editing the version string to the legacy review schema.
                return
            self._target_artifact_bases = bases
            self._target_artifact_hash = hashlib.sha256(raw).hexdigest()
        except (OSError, ValueError, TypeError, AttributeError):
            logger.debug("weather artifact has no compatible target manifest: %s", path)

    def _target_components_loaded(self, names: set[str]) -> bool:
        """A legacy loader's fallback cannot inherit a failed component's attestation."""
        xgb_files = {
            "xgb_model.json",
            "feature_names.json",
            "venn_abers.json",
            "beta_cal.json",
            "feature_schema.json",
        }
        if names & xgb_files:
            features = self._xgb_features
            if (
                not {"xgb_model.json", "feature_names.json"} <= names
                or self._xgb_model is None
                or self._feature_extractor is None
                or not isinstance(features, list)
                or not features
                or not all(isinstance(name, str) and name for name in features)
                or len(set(features)) != len(features)
                or self._xgb_model.n_features_in_ != len(features)
            ):
                return False
        if "venn_abers.json" in names:
            cal = self._venn_abers
            if (
                cal is None
                or not cal._fitted
                or not cal._scores
                or len(cal._scores) != len(cal._labels)
            ):
                return False
        if "beta_cal.json" in names:
            if self._beta_cal is None or not all(
                math.isfinite(value)
                for value in (self._beta_cal.a, self._beta_cal.b, self._beta_cal.c)
            ):
                return False
        if "feature_schema.json" in names and (
            self._feature_schema is None
            or self._feature_schema.feature_names() != self._xgb_features
        ):
            return False
        return not (
            "bayesian/posterior.json" in names
            and (self._bayesian_expert is None or not self._bayesian_expert.is_fitted)
        )

    def supports_weather_target(self, target: Any) -> bool:
        """Whether the loaded bundle declares this exact station/product/metric basis."""
        from sibyl.domains.weather.data.openmeteo_fetcher import forecast_location_basis

        if self._source_bias_state:
            from dataclasses import asdict

            from sibyl.domains.weather.corpus import digest

            try:
                current = {
                    city: {season: asdict(row) for season, row in seasons.items()}
                    for city, seasons in self._bias._biases.items()
                }
                if digest(current) != self._source_bias_state:
                    return False
            except (ValueError, TypeError, AttributeError):
                return False
        required = {
            "station": target.station,
            "product": target.product,
            "metric": target.metric,
            "units": target.units,
            "geometry_version": target.version,
            "forecast_location_basis": forecast_location_basis(target.city),
        }
        from sibyl.domains.weather.data.bias_correction import _get_season

        return any(
            ("season" not in basis or basis["season"] == _get_season(target.target_date))
            and all(basis.get(k) == v for k, v in required.items())
            for basis in self._target_artifact_bases
        )

    def verified_source_bases(self) -> list[dict]:
        """Return detached, source-validated configuration for the capture producer."""
        import copy

        return copy.deepcopy([b for b in self._target_artifact_bases if b.get("predictor_basis")])

    def weather_target_memo_basis(self, target: Any) -> str:
        """Distribution-cache provenance shared by admitted sibling contracts.

        Legacy forecasts carry an empty token. A recorder must not project one
        into a verified target merely because city/date/temperature match.
        """
        if not self.supports_weather_target(target):
            return ""
        return ":".join(
            (
                self._target_artifact_hash,
                target.station,
                target.product,
                target.metric,
                target.units,
                target.version,
            )
        )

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

        from sibyl.domains.weather.contract_geometry import (
            eligible,
            get_target,
            probability_from_canonical,
        )

        if not eligible(metadata, contract_id):
            return self._no_prediction("unverified_weather_target")
        target = get_target(contract_id)
        source_bias: dict[str, Any] | None = None
        if target is not None:
            if not self.supports_weather_target(target):
                return self._no_prediction("incompatible_weather_artifact_basis")
            city = target.city
            source_bases = [b for b in self._target_artifact_bases if b.get("predictor_basis")]
            if source_bases:
                from sibyl.domains.weather.corpus import materialize_forecast
                from sibyl.domains.weather.data.bias_correction import _get_season

                try:
                    source_context = materialize_forecast(
                        context["weather_forecast_capture"], target, decision_at=datetime.now(UTC)
                    )
                    if not any(
                        b["station"] == target.station
                        and b["season"] == _get_season(target.target_date)
                        and all(
                            source_context[k] == b[k]
                            for k in (
                                "predictor_basis",
                                "run_lead_hours",
                                "grid_latitude",
                                "grid_longitude",
                            )
                        )
                        for b in source_bases
                    ):
                        raise ValueError("forecast outside fitted basis")
                except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                    return self._no_prediction("unverified_weather_forecast_source")
                # Reconstruct from source bytes. Caller-provided temperatures,
                # ensembles, learned transforms and context timestamps cannot
                # change this admitted bias-only predictor composition.
                context = source_context
                source_bias = json.loads(self._source_bias_parameters)[city][
                    _get_season(target.target_date)
                ]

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
                "weather_target": None if target is None else target.to_dict(),
            },
        )

        # Apply bias correction
        if source_bias is not None:
            # Use the detached validated snapshot even if a legacy updater races
            # after admission. Subsequent admission refuses the mutated state.
            corrected_temp = float(forecast_temp) - source_bias["bias_mean"]
            sigma = source_bias["bias_std"]
        else:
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

        # Venue contracts project ONE coherent endpoint CDF into their actual YES
        # event. An interval's midpoint is never a model threshold.
        points = (
            [float(threshold)] if target is None else [t for t in target.cutpoints if t is not None]
        )
        if target is not None:
            from sibyl.domains.weather import ladder_cache

            ladder_cache.register(city, target_date, contract_type, points)
        endpoint_probs: dict[float, float] = {}
        xgb_prob = None
        for point in points:
            canonical, xgb_prob = self._canonical_probability(
                contract_type=contract_type,
                threshold=point,
                corrected_temp=corrected_temp,
                sigma=sigma,
                forecast_temp=float(forecast_temp),
                city=city,
                target_date=target_date,
                context=context,
                bayesian_prob=bayesian_prob,
                seasonal_blend=seasonal_blend,
            )
            coherent = self._coherent_ladder_probability(
                city=city,
                target_date=target_date,
                contract_type=contract_type,
                threshold=point,
                corrected_temp=corrected_temp,
                sigma=sigma,
                forecast_temp=float(forecast_temp),
                context=context,
                bayesian_prob=bayesian_prob,
                seasonal_blend=seasonal_blend,
                target_basis="" if target is None else self.weather_target_memo_basis(target),
            )
            endpoint_probs[point] = canonical if coherent is None else coherent
        probability = probability_from_canonical(metadata, endpoint_probs)
        if probability is None:
            return self._no_prediction("unavailable_weather_endpoint_distribution")
        # Clamping every interval to 1–99% would destroy partition mass. Clamped
        # endpoints already form a valid distribution; interval differences can be 0.
        probability = _safe_clamp(probability, 0.0, 1.0) if target else _safe_clamp(probability)
        if xgb_prob is not None and bayesian_prob is not None:
            model_type = "weather_gfs+xgboost+bayesian"
        elif xgb_prob is not None:
            model_type = "weather_gfs+xgboost"
        elif bayesian_prob is not None:
            model_type = "weather_gfs+bayesian"
        else:
            model_type = "weather_gfs_bias_corrected"

        # Confidence scales with:
        # 1. Forecast horizon (implicit in sigma)
        # 2. Distance from 50/50 (extreme predictions = more confident)
        # 3. Number of bias observations
        from sibyl.domains.weather.data.bias_correction import _get_season as _gs

        city_bias = self._bias._biases.get(city.upper(), {})
        season_bias = city_bias.get(_gs(target_date))
        n_obs = (
            source_bias["n_observations"]
            if source_bias is not None
            else season_bias.n_observations
            if season_bias
            else 0
        )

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
        if target is not None:
            result["weather_target"] = target.to_dict()
            result["artifact_basis_id"] = self._target_artifact_hash
            if context.get("predictor_basis"):
                result["domain"] = "weather"
                result["features"] = {
                    "forecast_high_f": float(forecast_temp),
                    "corrected_temp_f": float(corrected_temp),
                    "sigma_f": float(sigma),
                    "run_lead_hours": float(context["run_lead_hours"]),
                    **{f"cutpoint_{i}_f": float(point) for i, point in enumerate(points)},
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
        target_basis: str = "",
    ) -> float | None:
        """This strike's PAVA-coherent canonical probability, or None.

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

            thresholds = ladder_cache.get(city, target_date, contract_type)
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
                target_basis,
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
                self.enforce_monotonicity(preds, contract_type=contract_type)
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
            predictions[orig_idx]["probability"] = max(0.01, min(0.99, probs[k]))

        return predictions

    @staticmethod
    def _no_prediction(reason: str) -> dict[str, Any]:
        """Return a neutral prediction when we can't make a forecast."""
        return {
            "probability": 0.5,
            "confidence": 0.0,
            "model_type": "weather_no_prediction",
            "skip_reason": reason,
        }
