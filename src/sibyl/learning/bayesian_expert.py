"""Bayesian expert — loads posterior draws from R-trained brms/Stan models.

Architecture:
    Training happens offline in R (brms/cmdstanr). The R script exports
    posterior draws as a JSON artifact. This class loads those draws and
    runs inference via pure numpy matrix ops — no R dependency at runtime.

    For a logistic model with p features and N posterior draws:
        β_draws: (N, p+1) matrix (intercept + feature coefficients)
        predict: sigmoid(X @ β_draws.T).mean(axis=1) → P(Y=1)

    Credible intervals come for free from the posterior distribution,
    providing uncertainty quantification that feeds into Kelly sizing.

Subclasses:
    Domain-specific experts override _preprocess_features() for group-level
    random effects and on_observation() for online conjugate updating
    (weather bias correction, economics regime tracking).

Usage:
    expert = BayesianExpert.load("models/nfl_bayesian_v1/bayesian")
    prob = expert.predict_single(features, feature_names)
    lo, hi = expert.credible_interval(features, feature_names)
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


class MissingFeatureError(ValueError):
    """A feature the model *declares* was absent from the input dict.

    This is schema drift between the trained artifact and the live extractor —
    an upstream bug, not a data outage.  Raised only by subclasses that opt in
    via :attr:`BayesianExpert._require_declared_features`; see that attribute
    for why the default stays lenient.

    Subclasses ``ValueError`` so the existing caller idiom
    (``except Exception`` / ``except ValueError`` → fall back to the rule-based
    estimator) keeps working unchanged.
    """


class NonFinitePredictionError(ValueError):
    """A prediction evaluated to NaN or +/-inf.

    Exists because ``max(lo, min(hi, NaN))`` returns ``hi`` in CPython — every
    NaN comparison is False, so ``min`` keeps its first argument.  A plain
    clamp therefore *launders* a starved feature vector into a maximally
    confident prediction instead of surfacing it.  Fail closed instead.
    """


def _sigmoid(x: np.ndarray) -> np.ndarray:
    """Numerically stable sigmoid via clipping."""
    x = np.asarray(x, dtype=np.float64)
    x_clipped = np.clip(x, -500.0, 500.0)
    pos = x_clipped >= 0
    result = np.empty_like(x_clipped)
    result[pos] = 1.0 / (1.0 + np.exp(-x_clipped[pos]))
    neg = ~pos
    exp_x = np.exp(x_clipped[neg])
    result[neg] = exp_x / (1.0 + exp_x)
    return result  # type: ignore[no-any-return]


def find_bayesian_artifact(
    model_dir: Path | str,
    *,
    sibling_dirs: tuple[str, ...] = (),
) -> Path | None:
    """Locate a Bayesian posterior.json artifact from the canonical paths.

    Sibyl Bayesian artifacts ship in two layouts depending on the domain
    (and whether the Bayesian was trained in the same cycle as the XGBoost
    model or separately):

        <model_dir>/bayesian/posterior.json           — co-located, preferred.
        <model_dir>/../<sibling>/bayesian/posterior.json — sibling directory.

    Several domains historically had a silent loading bug because their
    model.py only checked the co-located path while the actual artifact
    lived in a sibling directory (e.g. ``models/equities_v7/`` is the
    XGBoost model dir, but the Bayesian lives in
    ``models/equities_bayesian_v1/bayesian/``).  This helper centralizes
    the resolution and eliminates that bug class.

    Args:
        model_dir: The XGBoost model directory (e.g. ``models/equities_v7``).
            Accepts a ``Path`` or string.
        sibling_dirs: Sibling-directory names to try as fallbacks.  These
            are interpreted relative to ``model_dir.parent``.  Pass an empty
            tuple to only check the co-located path.

    Returns:
        The first directory containing ``posterior.json``, or ``None`` if
        no artifact is found.

    Example::

        bayesian_dir = find_bayesian_artifact(
            "models/nhl_v2",
            sibling_dirs=("nhl_bayesian_v1",),
        )
        if bayesian_dir is not None:
            expert = NHLBayesianExpert.load(bayesian_dir)
    """
    model_dir = Path(model_dir)
    candidates: list[Path] = [model_dir / "bayesian"]
    for sibling in sibling_dirs:
        candidates.append(model_dir.parent / sibling / "bayesian")
    for candidate in candidates:
        if (candidate / "posterior.json").exists():
            return candidate
    return None


class BayesianExpert:
    """Loads posterior draws from R-trained brms/Stan model.

    Parameters
    ----------
    model_type:
        Identifier for the Stan/brms model that generated the draws.
    domain:
        Domain this expert belongs to (nfl, crypto, economics, etc.).
    n_draws:
        Number of posterior draws stored in the artifact.
    feature_names:
        Ordered feature names matching the coefficient columns.
    intercept_draws:
        1-D array of intercept posterior draws (n_draws,).
    coef_draws:
        2-D array of coefficient posterior draws (n_draws, n_features).
    random_effects:
        Optional group-level random effects {group_var: {level: draws}}.
    diagnostics:
        MCMC diagnostics from R (Rhat, ESS, LOO-ELPD).
    """

    #: Opt-in enforcement that every declared feature name is *present* in the
    #: input dict (see :meth:`_build_feature_vector`). Default ``False``
    #: preserves the historical 0.0 substitution that the MLB and NHL adapters
    #: document a dependency on. Subclasses whose artifacts consume
    #: unstandardized level features should override this to ``True``.
    _require_declared_features: bool = False

    def __init__(
        self,
        *,
        model_type: str = "",
        domain: str = "",
        n_draws: int = 0,
        feature_names: list[str] | None = None,
        intercept_draws: np.ndarray | None = None,
        coef_draws: np.ndarray | None = None,
        random_effects: dict[str, dict[str, np.ndarray]] | None = None,
        diagnostics: dict[str, float] | None = None,
    ) -> None:
        self._model_type = model_type
        self._domain = domain
        self._n_draws = n_draws
        self._feature_names = feature_names or []
        self._intercept_draws = intercept_draws
        self._coef_draws = coef_draws
        self._random_effects = random_effects or {}
        self._diagnostics = diagnostics or {}

    def predict_single(self, features: dict[str, float], feature_names: list[str]) -> float:
        """Single prediction: sigmoid(X @ β_draws.T).mean().

        Parameters
        ----------
        features:
            Feature name → value mapping for this observation.
        feature_names:
            Ordered feature names (may be a superset of model features).

        Returns
        -------
        Probability in [0, 1].
        """
        if not self.is_fitted:
            raise ValueError("BayesianExpert has not been loaded")
        X = self._build_feature_vector(features)
        logits = self._compute_logits(X, features)
        probs = _sigmoid(logits)
        return float(np.mean(probs))

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """Batch prediction over posterior draws.

        Parameters
        ----------
        X:
            Feature matrix (n_samples, n_features) with columns matching
            self._feature_names ordering.

        Returns
        -------
        1-D array of probabilities (n_samples,).
        """
        if not self.is_fitted:
            raise ValueError("BayesianExpert has not been loaded")
        assert self._intercept_draws is not None
        assert self._coef_draws is not None
        X = np.asarray(X, dtype=np.float64)
        # (n_samples, n_draws) = (n_samples, n_features) @ (n_features, n_draws)
        logits = X @ self._coef_draws.T + self._intercept_draws[np.newaxis, :]
        probs = _sigmoid(logits)
        return np.mean(probs, axis=1)  # type: ignore[no-any-return]

    def credible_interval(
        self,
        features: dict[str, float],
        feature_names: list[str],
        alpha: float = 0.05,
    ) -> tuple[float, float]:
        """Return (lower, upper) credible interval from posterior draws.

        Parameters
        ----------
        features:
            Feature name → value mapping.
        feature_names:
            Ordered feature names.
        alpha:
            Significance level (default 0.05 → 95% interval).

        Returns
        -------
        (lower, upper) probability bounds.
        """
        if not self.is_fitted:
            raise ValueError("BayesianExpert has not been loaded")
        X = self._build_feature_vector(features)
        logits = self._compute_logits(X, features)
        probs = _sigmoid(logits)
        lower = float(np.percentile(probs, 100 * alpha / 2))
        upper = float(np.percentile(probs, 100 * (1 - alpha / 2)))
        return (lower, upper)

    def posterior_std(self, features: dict[str, float], feature_names: list[str]) -> float:
        """Standard deviation of the posterior-predictive probability.

        A scalar uncertainty width over the same posterior draws that
        ``predict_single`` averages — the natural input to uncertainty-aware
        position sizing (wider posterior → smaller bet). Complements
        ``credible_interval`` for callers that want a single number rather than
        an interval; relate them via ``std ≈ (upper - lower) / (2 · z)``.

        Parameters
        ----------
        features:
            Feature name → value mapping for this observation.
        feature_names:
            Ordered feature names (may be a superset of model features).

        Returns
        -------
        Non-negative posterior std of the probability in [0, 1].
        """
        if not self.is_fitted:
            raise ValueError("BayesianExpert has not been loaded")
        X = self._build_feature_vector(features)
        logits = self._compute_logits(X, features)
        probs = _sigmoid(logits)
        return float(np.std(probs))

    def credible_interval_live(
        self,
        features: dict[str, float],
        feature_names: list[str],
        alpha: float = 0.05,
        drift_scale: float = 1.0,
    ) -> tuple[float, float]:
        """Drift-aware credible interval (roadmap B2).

        Widens the posterior-predictive spread by ``drift_scale`` (>= 1.0) around
        the posterior mean, so the interval reflects *elevated* model uncertainty
        when upstream features are drifting. Feed ``drift_scale`` from a drift
        detector (e.g. ``monitoring.psi_monitor`` PSI band or
        ``learning.drift_detector`` ADWIN) — 1.0 = no drift.

        Sampling happens here, not via the R worker: the expert already holds the
        full posterior draws (``coef_draws``/``intercept_draws``), so widening
        them locally is exact, whereas an R round-trip would only see a summary.

        At ``drift_scale == 1.0`` this returns *exactly* :meth:`credible_interval`
        (the no-drift / R-absent fallback), so callers can always use this method.

        Parameters
        ----------
        drift_scale:
            Variance-inflation factor for the predictive draws; must be >= 1.0.

        Returns
        -------
        (lower, upper) probability bounds — never narrower than the no-drift
        interval.
        """
        if not self.is_fitted:
            raise ValueError("BayesianExpert has not been loaded")
        if not np.isfinite(drift_scale) or drift_scale < 1.0:
            raise ValueError(f"drift_scale must be finite and >= 1.0, got {drift_scale}")
        X = self._build_feature_vector(features)
        logits = self._compute_logits(X, features)
        probs = _sigmoid(logits)
        mean = float(np.mean(probs))
        # Widen each draw's distance from the mean; clip back to [0, 1]. At
        # drift_scale == 1.0 this is the identity, so parity with
        # credible_interval() holds by construction.
        widened = np.clip(mean + (probs - mean) * drift_scale, 0.0, 1.0)
        lower = float(np.percentile(widened, 100 * alpha / 2))
        upper = float(np.percentile(widened, 100 * (1 - alpha / 2)))
        return (lower, upper)

    def predict_live(
        self,
        features: dict[str, float],
        feature_names: list[str],
        drift_scale: float = 1.0,
        alpha: float = 0.05,
    ) -> tuple[float, float, float]:
        """Point estimate + drift-aware credible interval in one call (roadmap B2).

        The point estimate is :meth:`predict_single` and is **drift-invariant** —
        widening inflates dispersion, not the posterior mean. Returns
        ``(point, lower, upper)``. With ``drift_scale == 1.0`` the interval equals
        :meth:`credible_interval`.
        """
        point = self.predict_single(features, feature_names)
        lower, upper = self.credible_interval_live(
            features, feature_names, alpha=alpha, drift_scale=drift_scale
        )
        return (point, lower, upper)

    def on_observation(self, observed: float, predicted: float) -> None:
        """Online conjugate update (no-op in base class).

        Subclasses (weather, economics) override this for online
        posterior updating after observing outcomes.
        """

    @property
    def is_fitted(self) -> bool:
        """True if posterior draws are loaded."""
        return (
            self._intercept_draws is not None and self._coef_draws is not None and self._n_draws > 0
        )

    @property
    def model_type(self) -> str:
        return self._model_type

    @property
    def domain(self) -> str:
        return self._domain

    @property
    def n_draws(self) -> int:
        return self._n_draws

    @property
    def feature_names(self) -> list[str]:
        return list(self._feature_names)

    @property
    def diagnostics(self) -> dict[str, float]:
        return dict(self._diagnostics)

    @property
    def random_effects(self) -> dict[str, dict[str, np.ndarray]]:
        return self._random_effects

    # -- Internal helpers -------------------------------------------------------

    def _build_feature_vector(self, features: dict[str, float]) -> np.ndarray:
        """Build 1-D feature vector from dict, ordered by model feature names.

        **ABSENT is not the same as NaN.** A key that is present with a NaN
        value is a data outage and is passed through as NaN, so the prediction
        layer's non-finite guard can fail closed on it. A key that is *absent
        entirely* means the artifact declares a feature the extractor never
        emits — schema drift, and a different bug with a different owner.

        ``0.0`` is only a defensible substitution for an absent key when the
        input is **standardized**, where 0.0 is the population mean. It is
        actively dangerous for an unstandardized level: the economics PAYROLLS
        artifact declares ``unemployment_level`` (coefficient ~-479) that the
        extractor never emits, and substituting 0.0 for a ~4.1 unemployment
        rate deleted a ~-1965 contribution — turning a +119K payrolls forecast
        into +2180K and pricing every strike at 0.98.

        Subclasses whose features are unstandardized therefore set
        :attr:`_require_declared_features` to fail closed instead. The default
        stays lenient because the MLB and NHL adapters *document* their
        reliance on the 0.0 default: their artifacts consume ``home_minus_away``
        diff features, where 0.0 genuinely means "no difference", and their
        adapters intentionally drop unresolvable source values.

        Note: predict_single uses model feature names, not the feature_names
        param (which is documented as potentially being a superset). The model
        uses its own trained feature ordering.

        Raises:
            MissingFeatureError: if :attr:`_require_declared_features` is set
                and any declared feature name is absent from *features*.
        """
        missing = [f for f in self._feature_names if f not in features]
        if missing:
            if self._require_declared_features:
                raise MissingFeatureError(
                    f"{type(self).__name__} ({self._domain or 'unknown'}/"
                    f"{self._model_type or 'unknown'}) declares "
                    f"{len(missing)}/{len(self._feature_names)} feature(s) the caller did "
                    f"not supply: {sorted(missing)}. Substituting 0.0 for an unstandardized "
                    "feature silently deletes its coefficient contribution, so this expert "
                    "abstains instead. Fix the extractor/artifact name mismatch."
                )
            logger.debug(
                "BayesianExpert: %d/%d features missing, using 0.0 default",
                len(missing),
                len(self._feature_names),
            )
        return np.array(
            [features.get(f, 0.0) for f in self._feature_names],
            dtype=np.float64,
        )

    def _compute_logits(
        self, X: np.ndarray, features: dict[str, float] | None = None
    ) -> np.ndarray:
        """Compute logits across all posterior draws for a single observation.

        Returns 1-D array of shape (n_draws,).
        Subclasses can override to add random effects.
        """
        assert self._intercept_draws is not None
        assert self._coef_draws is not None
        # (n_draws,) = (n_draws, n_features) @ (n_features,) + (n_draws,)
        return self._coef_draws @ X + self._intercept_draws  # type: ignore[no-any-return]

    # -- Persistence ------------------------------------------------------------

    _REQUIRED_KEYS = frozenset({"feature_names", "fixed_effects", "n_draws"})

    def save(self, path: str | Path) -> None:
        """Save posterior draws and metadata as JSON artifact."""
        if not self.is_fitted:
            raise ValueError("Cannot save unfitted BayesianExpert")
        p = Path(path)
        p.mkdir(parents=True, exist_ok=True)

        assert self._intercept_draws is not None
        assert self._coef_draws is not None

        # Build fixed effects dict: {name: [draws...]}
        fixed_effects: dict[str, list[float]] = {
            "intercept": self._intercept_draws.tolist(),
        }
        for i, name in enumerate(self._feature_names):
            fixed_effects[name] = self._coef_draws[:, i].tolist()

        # Build random effects dict
        random_effects: dict[str, dict[str, list[float]]] = {}
        for group_var, levels in self._random_effects.items():
            random_effects[group_var] = {level: draws.tolist() for level, draws in levels.items()}

        artifact: dict[str, Any] = {
            "model_type": self._model_type,
            "domain": self._domain,
            "version": 1,
            "n_draws": self._n_draws,
            "feature_names": self._feature_names,
            "fixed_effects": fixed_effects,
            "random_effects": random_effects,
            "diagnostics": self._diagnostics,
        }

        with open(p / "posterior.json", "w") as f:
            json.dump(artifact, f, indent=2)

        logger.info(
            "BayesianExpert saved to %s (%d draws, %d features)",
            p,
            self._n_draws,
            len(self._feature_names),
        )

    @classmethod
    def load(cls, path: str | Path) -> BayesianExpert:
        """Load posterior draws from JSON artifact.

        Parameters
        ----------
        path:
            Directory containing posterior.json.

        Returns
        -------
        Fitted BayesianExpert instance.
        """
        p = Path(path)
        artifact_path = p / "posterior.json"
        if not artifact_path.exists():
            raise FileNotFoundError(f"No posterior.json in {p}")

        with open(artifact_path) as f:
            try:
                artifact = json.load(f)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON in {artifact_path}: {exc}") from exc

        # Schema validation
        missing = cls._REQUIRED_KEYS - set(artifact.keys())
        if missing:
            raise ValueError(f"posterior.json missing required keys: {missing}")
        if not isinstance(artifact["feature_names"], list):
            raise ValueError("feature_names must be a list")
        if not isinstance(artifact["fixed_effects"], dict):
            raise ValueError("fixed_effects must be a dict")
        if "intercept" not in artifact["fixed_effects"]:
            raise ValueError("fixed_effects must contain 'intercept'")

        # Diagnostics warnings (non-fatal)
        # Accept both naming conventions: brms exports use max_rhat/min_ess_ratio,
        # cmdstanr exports use rhat_max/ess_bulk_min.
        diag = artifact.get("diagnostics", {})
        max_rhat = diag.get("max_rhat") if "max_rhat" in diag else diag.get("rhat_max")
        min_ess = diag.get("min_ess_ratio") if "min_ess_ratio" in diag else diag.get("ess_bulk_min")
        # Convergence threshold matches the export-side gate
        # (cli/training.py: `converged = max_rhat <= 1.01`). This stays a
        # structured WARNING, not a hard load-time gate yet (roadmap B0):
        # tightening from the old 1.05 surfaces marginal posteriors without
        # taking a domain offline. The offending parameter name is included
        # when the artifact records it (max_rhat_param / rhat_max_param).
        if max_rhat is not None and max_rhat > 1.01:
            rhat_param = diag.get("max_rhat_param") or diag.get("rhat_max_param")
            logger.warning(
                "Rhat %.4f > 1.01%s in %s — MCMC convergence questionable",
                max_rhat,
                f" (param {rhat_param})" if rhat_param else "",
                p,
            )
        if min_ess is not None and min_ess < 0.1:
            logger.warning(
                "ESS ratio < 0.1 (%s) in %s — posterior draws may be unreliable",
                min_ess,
                p,
            )

        feature_names: list[str] = artifact["feature_names"]
        fixed = artifact["fixed_effects"]
        n_draws = artifact["n_draws"]

        intercept_draws = np.array(fixed["intercept"], dtype=np.float64)
        coef_draws = np.column_stack(
            [np.array(fixed[name], dtype=np.float64) for name in feature_names]
        )

        # Load random effects. Some artifacts (e.g. flat-logistic crypto)
        # serialize an empty list `[]` for random_effects rather than the
        # expected dict; treat that as "no random effects" rather than a
        # crash.
        random_effects: dict[str, dict[str, np.ndarray]] = {}
        re_raw = artifact.get("random_effects", {})
        if isinstance(re_raw, dict):
            for group_var, levels in re_raw.items():
                random_effects[group_var] = {
                    level: np.array(draws, dtype=np.float64) for level, draws in levels.items()
                }

        expert = cls(
            model_type=artifact.get("model_type", ""),
            domain=artifact.get("domain", ""),
            n_draws=n_draws,
            feature_names=feature_names,
            intercept_draws=intercept_draws,
            coef_draws=coef_draws,
            random_effects=random_effects,
            diagnostics=artifact.get("diagnostics", {}),
        )

        logger.info(
            "BayesianExpert loaded from %s (%d draws, %d features, domain=%s)",
            p,
            n_draws,
            len(feature_names),
            expert._domain,
        )
        return expert
