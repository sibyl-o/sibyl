"""S4 distributional challenger — LightGBM quantile CDF over log-returns.

``crypto_dist_v1`` predicts the settle-time price *distribution* and derives
coherent bracket probabilities from it, aligning the training loss (pinball
across a 49-level quantile grid) with the live event-level RPS metric. The
incumbent v16b trains a per-bracket *binary* objective, so its per-bracket
outputs carry no joint constraint — the event ladder has to isotonic-repair
them post-hoc. Here the model IS the distribution: one CDF per event, bracket
probabilities read off it by construction (panel-reviewed architecture,
2026-07-03).

Pipeline
--------

1. Train one LightGBM booster per quantile level τ on pinball loss with
   LOG-RETURN targets ``y = ln(settle_price / spot_at_decision)`` (never raw
   prices — symmetric up/down handling).
2. At predict time: per-quantile log-returns → sort repair of quantile
   crossings (crossing *rate* tracked as an instability diagnostic; > 5 %
   warns) → monotone piecewise-linear CDF in log-return space.
3. Bracket boundaries map into log-return space via the decision-time spot
   (``r = ln(strike / spot)``); ``P(bracket) = CDF(r_cap) − CDF(r_floor)``.
4. Tails: NO parametric tail model — bounded support (CDF clamps to 0/1
   beyond the outermost quantiles) + a per-bracket probability floor
   (:data:`BRACKET_PROB_FLOOR`) + final L1 renormalization across the event
   partition. If ``|Σp − 1| > 1e-4`` after normalization the model REFUSES to
   emit (:class:`CoherenceError`, fail-closed) — never a silently-broken PMF.

The cohort-shadow adapter (:class:`DistCohortPredictor`) satisfies the same
duck-type as ``SingleExpertPredictor`` (``model_id`` / ``architecture`` /
``lookback`` / ``predict(seq) → .probability`` / ``rolling_tracker``) so the
existing ``CohortShadowDaemon`` + ``CohortShadowRunner`` can score it per
contract without modification.

Quantile grid (49 levels, denser near the median)
-------------------------------------------------

``{0.01, 0.02, 0.03}`` and ``{0.97, 0.98, 0.99}`` tails, a 0.05-step body
from 0.05 to 0.95, and a dense 0.01-step center from 0.35 to 0.65::

    0.01 0.02 0.03 0.05 0.10 0.15 0.20 0.25 0.30
    0.35 0.36 ... 0.64 0.65        (31 levels, 0.01 step)
    0.70 0.75 0.80 0.85 0.90 0.95 0.97 0.98 0.99

Money is in cents everywhere else in Sibyl; this module deals in
*probabilities* and *log-returns* only — strike/spot inputs are exchange
price levels (e.g. Kalshi USD strikes), never Sibyl monetary amounts.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    import lightgbm

logger = logging.getLogger(__name__)


# ── Pre-registered constants (see PR body / manifest) ─────────────────────


def _build_quantile_grid() -> tuple[float, ...]:
    """49 quantile levels, denser near the median (documented in module docstring)."""
    tails_lo = [0.01, 0.02, 0.03]
    tails_hi = [0.97, 0.98, 0.99]
    body = [round(0.05 * k, 2) for k in range(1, 20)]  # 0.05 … 0.95
    center = [round(0.35 + 0.01 * k, 2) for k in range(0, 31)]  # 0.35 … 0.65
    grid = sorted(set(tails_lo + body + center + tails_hi))
    if len(grid) != 49:  # pragma: no cover — construction invariant
        raise AssertionError(f"quantile grid must have 49 levels, got {len(grid)}")
    return tuple(grid)


QUANTILE_GRID: tuple[float, ...] = _build_quantile_grid()

#: Per-bracket probability floor applied before the final L1 renormalization.
BRACKET_PROB_FLOOR: float = 0.005

#: Coherence tolerance on |Σp − 1| after renormalization (fail-closed beyond).
COHERENCE_TOL: float = 1e-4

#: Quantile-crossing rate above which the prediction is flagged unstable.
CROSSING_RATE_WARN: float = 0.05

#: Architecture tag used by the cohort config + adapter dispatch.
DIST_ARCHITECTURE: str = "dist_lgbm_quantile"

#: Pre-registered LightGBM hyperparameters (fixed BEFORE any evaluation run;
#: changing them post-hoc invalidates the pre-registration — see PR body).
DEFAULT_LGBM_PARAMS: dict[str, Any] = {
    "objective": "quantile",
    "num_leaves": 63,
    "learning_rate": 0.05,
    "feature_fraction": 0.8,
    "bagging_fraction": 0.8,
    "bagging_freq": 1,
    "min_data_in_leaf": 50,
    "lambda_l2": 1.0,
    "verbosity": -1,
}

#: Boosting-round budget; actual n_estimators is early-stopped on validation
#: pinball loss (pre-registered: max 2000 rounds, patience 50).
MAX_BOOST_ROUNDS: int = 2000
EARLY_STOPPING_ROUNDS: int = 50

#: Features that encode BRACKET GEOMETRY (strike-dependent). The distribution
#: of the settle-time log-return does not depend on which bracket we happen to
#: be pricing, so these are excluded from the model's inputs — that exclusion
#: is what makes the per-event CDF unique and the bracket PMF coherent by
#: construction. ``tte_days`` (horizon) and ``iv_rv_gap`` stay: they are
#: strike-independent.
GEOMETRY_FEATURES: frozenset[str] = frozenset({"moneyness", "norm_distance"})

MANIFEST_NAME = "manifest.json"


class CoherenceError(RuntimeError):
    """Raised when a bracket PMF cannot be emitted coherently (fail-closed)."""


# ── Quantile repair + CDF ─────────────────────────────────────────────────


def repair_quantile_crossings(values: np.ndarray) -> tuple[np.ndarray, float]:
    """Sort-repair a quantile vector; return (repaired, crossing_rate).

    ``values`` are the predicted log-return quantiles at ascending levels.
    A valid quantile function is non-decreasing; independent per-quantile
    boosters can cross. Sorting is the L1-optimal rearrangement repair
    (Chernozhukov et al. 2010). ``crossing_rate`` is the fraction of adjacent
    pairs that violated monotonicity BEFORE repair — > 5 % signals model
    instability (:data:`CROSSING_RATE_WARN`).
    """
    v = np.asarray(values, dtype=float)
    if v.ndim != 1 or v.size < 2:
        raise ValueError(f"expected 1D quantile vector with >=2 levels, got shape {v.shape}")
    if not np.all(np.isfinite(v)):
        raise ValueError("quantile vector contains non-finite values")
    violations = int(np.sum(np.diff(v) < 0))
    rate = violations / (v.size - 1)
    return np.sort(v), rate


@dataclass(frozen=True)
class QuantileCDF:
    """Monotone piecewise-linear CDF in log-return space.

    Built from a *repaired* (non-decreasing) quantile vector. Bounded
    support: CDF is clamped to 0 below the lowest quantile value and to 1
    above the highest (no parametric tail — panel decision).
    """

    levels: np.ndarray  # ascending quantile levels, e.g. QUANTILE_GRID
    values: np.ndarray  # repaired non-decreasing log-return quantiles
    crossing_rate: float = 0.0

    def __post_init__(self) -> None:
        lv = np.asarray(self.levels, dtype=float)
        va = np.asarray(self.values, dtype=float)
        if lv.shape != va.shape or lv.ndim != 1:
            raise ValueError(f"levels/values shape mismatch: {lv.shape} vs {va.shape}")
        if np.any(np.diff(lv) <= 0):
            raise ValueError("levels must be strictly increasing")
        if np.any(np.diff(va) < 0):
            raise ValueError("values must be non-decreasing (run repair_quantile_crossings)")
        object.__setattr__(self, "levels", lv)
        object.__setattr__(self, "values", va)

    @property
    def unstable(self) -> bool:
        """True when the pre-repair crossing rate exceeded the warn threshold."""
        return self.crossing_rate > CROSSING_RATE_WARN

    def cdf(self, log_return: float) -> float:
        """P(settle log-return <= ``log_return``); clamped 0/1 beyond support."""
        x = float(log_return)
        if not np.isfinite(x):
            raise ValueError(f"log_return must be finite, got {x}")
        if x < self.values[0]:
            return 0.0
        if x > self.values[-1]:
            return 1.0
        # Flat (duplicate-value) segments: np.interp returns a value on the
        # jump, which is fine for a CDF read.
        return float(np.interp(x, self.values, self.levels))

    def p_above(self, log_return: float) -> float:
        """P(settle log-return > ``log_return``) = 1 − CDF."""
        return 1.0 - self.cdf(log_return)

    def pit(self, realized_log_return: float) -> float:
        """Probability-integral-transform value of the realized outcome."""
        return self.cdf(realized_log_return)

    def central_interval(self, coverage: float) -> tuple[float, float]:
        """Central predictive interval (log-return space) at ``coverage``."""
        if not 0.0 < coverage < 1.0:
            raise ValueError(f"coverage must be in (0,1), got {coverage}")
        alpha = (1.0 - coverage) / 2.0
        lo = float(np.interp(alpha, self.levels, self.values))
        hi = float(np.interp(1.0 - alpha, self.levels, self.values))
        return lo, hi


# ── Log-return boundary mapping + coherent bracket PMF ────────────────────


def strike_to_log_return(strike: float, spot: float) -> float:
    """Map a price-level boundary into log-return space: ``ln(strike/spot)``."""
    if spot <= 0 or strike <= 0:
        raise ValueError(f"strike and spot must be positive (strike={strike}, spot={spot})")
    return float(np.log(strike / spot))


def log_return_to_strike(log_return: float, spot: float) -> float:
    """Inverse of :func:`strike_to_log_return` (round-trip tested)."""
    if spot <= 0:
        raise ValueError(f"spot must be positive, got {spot}")
    return float(spot * np.exp(log_return))


def _market_bounds(market: dict[str, Any]) -> tuple[str | None, float | None, float | None]:
    """(strike_type, floor, cap) with the ContractMetadata.extra aliases.

    Same key semantics as ``event_ladder._market_bounds`` (kept local: that
    helper is module-private and this module must not grow a coupling to the
    ladder's internals).
    """
    st = market.get("strike_type")
    floor = market.get("floor_strike")
    if floor is None:
        floor = market.get("floor")
    cap = market.get("cap_strike")
    if cap is None:
        cap = market.get("cap")
    return (
        st,
        (float(floor) if floor is not None else None),
        (float(cap) if cap is not None else None),
    )


@dataclass(frozen=True)
class BracketPMF:
    """Coherent per-bracket probabilities + diagnostics for one event."""

    probs: dict[str, float]  # ticker → P(bracket settles YES)
    prob_sum_raw: float  # Σ before floor+renorm (partition completeness check)
    crossing_rate: float
    n_floored: int  # brackets lifted to the probability floor


def bracket_pmf_from_cdf(
    cdf: QuantileCDF,
    markets: list[dict[str, Any]],
    spot: float,
    *,
    ticker_key: str = "ticker",
    prob_floor: float = BRACKET_PROB_FLOOR,
    tol: float = COHERENCE_TOL,
) -> BracketPMF:
    """Coherent bracket probabilities for one scalar-bracket event.

    Each market dict carries ``strike_type`` (less/between/greater) +
    ``floor_strike``/``cap_strike`` (or ``floor``/``cap`` aliases) in exchange
    price levels. Boundaries map to log-return space via ``spot`` and the
    bracket probability is the CDF increment. Then: per-bracket floor →
    L1 renormalization → coherence assertion (fail-closed
    :class:`CoherenceError` on violation — the caller must NOT emit).
    """
    if not markets:
        raise CoherenceError("no markets supplied — nothing to place on the partition")

    raw: dict[str, float] = {}
    for m in markets:
        st, floor, cap = _market_bounds(m)
        ticker = m.get(ticker_key) or m.get("contract_id")
        if not ticker:
            raise CoherenceError(f"market missing {ticker_key!r}/contract_id: {m!r}")
        if st == "less" and cap is not None:
            p = cdf.cdf(strike_to_log_return(cap, spot))
        elif st == "greater" and floor is not None:
            p = cdf.p_above(strike_to_log_return(floor, spot))
        elif st == "between" and floor is not None and cap is not None:
            if cap <= floor:
                raise CoherenceError(f"between bracket with cap<=floor: {m!r}")
            p = cdf.cdf(strike_to_log_return(cap, spot)) - cdf.cdf(
                strike_to_log_return(floor, spot)
            )
        else:
            raise CoherenceError(
                f"cannot place market on partition: strike_type={st!r} floor={floor} cap={cap}"
            )
        raw[str(ticker)] = max(0.0, p)

    prob_sum_raw = float(sum(raw.values()))
    floored = {t: max(p, prob_floor) for t, p in raw.items()}
    n_floored = sum(1 for t in raw if raw[t] < prob_floor)
    total = float(sum(floored.values()))
    if not np.isfinite(total) or total <= 0:
        raise CoherenceError(f"degenerate bracket mass (Σ={total}) — refusing to emit")
    probs = {t: p / total for t, p in floored.items()}

    final_sum = float(sum(probs.values()))
    if abs(final_sum - 1.0) > tol:
        raise CoherenceError(
            f"|Σp − 1| = {abs(final_sum - 1.0):.3e} > {tol} after renormalization — "
            "refusing to emit an incoherent PMF"
        )
    return BracketPMF(
        probs=probs,
        prob_sum_raw=prob_sum_raw,
        crossing_rate=cdf.crossing_rate,
        n_floored=n_floored,
    )


# ── Pinball loss (shared by training early-stop + eval) ───────────────────


def pinball_loss(y_true: np.ndarray, y_pred: np.ndarray, tau: float) -> float:
    """Mean pinball (quantile) loss at level ``tau``."""
    yt = np.asarray(y_true, dtype=float)
    yp = np.asarray(y_pred, dtype=float)
    diff = yt - yp
    return float(np.mean(np.where(diff >= 0, tau * diff, (tau - 1.0) * diff)))


# ── The model ─────────────────────────────────────────────────────────────


@dataclass
class CryptoDistModel:
    """LightGBM quantile ensemble over settle-time log-returns.

    One booster per quantile level, all sharing the same feature matrix.
    ``feature_names`` are the model's INPUT features (geometry features
    excluded — see :data:`GEOMETRY_FEATURES`); ``extractor_feature_names`` is
    the FULL ``CryptoFeatureExtractor.feature_names()`` order captured at
    train time, needed by the cohort adapter to index rows the daemon builds.
    """

    quantiles: tuple[float, ...]
    feature_names: list[str]
    extractor_feature_names: list[str]
    params: dict[str, Any]
    interval: str = "1h"
    boosters: dict[float, lightgbm.Booster] = field(default_factory=dict)
    manifest: dict[str, Any] = field(default_factory=dict)

    # ── training ──────────────────────────────────────────────────────

    @classmethod
    def fit(
        cls,
        x_train: np.ndarray,
        y_train: np.ndarray,
        x_val: np.ndarray,
        y_val: np.ndarray,
        *,
        feature_names: list[str],
        extractor_feature_names: list[str],
        quantiles: tuple[float, ...] = QUANTILE_GRID,
        params: dict[str, Any] | None = None,
        interval: str = "1h",
        max_boost_rounds: int = MAX_BOOST_ROUNDS,
        early_stopping_rounds: int = EARLY_STOPPING_ROUNDS,
    ) -> CryptoDistModel:
        """Train one early-stopped booster per quantile level.

        Early stopping is on the VALIDATION pinball loss at each booster's own
        τ (LightGBM's native ``quantile`` metric), per the pre-registered
        hyperparameter spec.
        """
        import lightgbm as lgb

        base = dict(DEFAULT_LGBM_PARAMS)
        if params:
            base.update(params)
        if len(feature_names) != x_train.shape[1]:
            raise ValueError(
                f"feature_names ({len(feature_names)}) != X columns ({x_train.shape[1]})"
            )

        boosters: dict[float, Any] = {}
        best_iters: dict[str, int] = {}
        for tau in quantiles:
            p = dict(base)
            p["alpha"] = float(tau)
            train_set = lgb.Dataset(x_train, label=y_train, feature_name=list(feature_names))
            val_set = lgb.Dataset(x_val, label=y_val, reference=train_set)
            booster = lgb.train(
                p,
                train_set,
                num_boost_round=max_boost_rounds,
                valid_sets=[val_set],
                valid_names=["val"],
                callbacks=[
                    lgb.early_stopping(early_stopping_rounds, verbose=False),
                    lgb.log_evaluation(period=0),
                ],
            )
            boosters[float(tau)] = booster
            best_iters[f"{tau:.4f}"] = int(booster.best_iteration or 0)
            logger.debug("trained tau=%.4f best_iteration=%s", tau, booster.best_iteration)

        model = cls(
            quantiles=tuple(float(t) for t in quantiles),
            feature_names=list(feature_names),
            extractor_feature_names=list(extractor_feature_names),
            params=base,
            interval=interval,
            boosters=boosters,
        )
        model.manifest.update(
            {
                "best_iterations": best_iters,
                "n_train": int(len(y_train)),
                "n_val": int(len(y_val)),
            }
        )
        return model

    # ── inference ─────────────────────────────────────────────────────

    def predict_quantiles(self, x: np.ndarray) -> np.ndarray:
        """Raw per-quantile log-return predictions, shape ``(n, Q)`` (may cross)."""
        x = np.asarray(x, dtype=float)
        if x.ndim == 1:
            x = x[None, :]
        if x.shape[1] != len(self.feature_names):
            raise ValueError(f"X has {x.shape[1]} columns, model expects {len(self.feature_names)}")
        if not self.boosters:
            raise RuntimeError("model has no trained boosters (fit/load first)")
        cols = [
            np.asarray(
                self.boosters[tau].predict(
                    x, num_iteration=self.boosters[tau].best_iteration or None
                ),
                dtype=float,
            )
            for tau in self.quantiles
        ]
        return np.column_stack(cols)

    def predict_cdf(self, x_row: np.ndarray) -> QuantileCDF:
        """One row → repaired monotone CDF (with crossing-rate diagnostic)."""
        q = self.predict_quantiles(np.asarray(x_row, dtype=float))[0]
        repaired, rate = repair_quantile_crossings(q)
        if rate > CROSSING_RATE_WARN:
            logger.warning(
                "quantile crossing rate %.1f%% > %.0f%% — model instability",
                rate * 100,
                CROSSING_RATE_WARN * 100,
            )
        return QuantileCDF(
            levels=np.asarray(self.quantiles, dtype=float), values=repaired, crossing_rate=rate
        )

    # ── persistence ───────────────────────────────────────────────────

    @staticmethod
    def _booster_filename(tau: float) -> str:
        return f"q_{tau:.4f}.txt"

    def save(self, model_dir: str | Path, *, extra_manifest: dict[str, Any] | None = None) -> Path:
        """Write per-quantile boosters + ``manifest.json`` to ``model_dir``."""
        model_dir = Path(model_dir)
        model_dir.mkdir(parents=True, exist_ok=True)
        for tau, booster in self.boosters.items():
            booster.save_model(
                str(model_dir / self._booster_filename(tau)),
                num_iteration=booster.best_iteration or None,
            )
        manifest: dict[str, Any] = {
            "schema_version": 1,
            "architecture": DIST_ARCHITECTURE,
            "quantile_grid": list(self.quantiles),
            "feature_names": list(self.feature_names),
            "extractor_feature_names": list(self.extractor_feature_names),
            "params": self.params,
            "interval": self.interval,
            "saved_at": datetime.now(UTC).isoformat(),
            **self.manifest,
        }
        if extra_manifest:
            manifest.update(extra_manifest)
        tmp = model_dir / (MANIFEST_NAME + ".tmp")
        tmp.write_text(json.dumps(manifest, indent=2, default=str))
        tmp.rename(model_dir / MANIFEST_NAME)
        return model_dir

    @classmethod
    def load(cls, model_dir: str | Path) -> CryptoDistModel:
        """Load boosters + manifest written by :meth:`save`."""
        import lightgbm as lgb

        model_dir = Path(model_dir)
        manifest_path = model_dir / MANIFEST_NAME
        if not manifest_path.is_file():
            raise FileNotFoundError(f"no {MANIFEST_NAME} in {model_dir}")
        manifest = json.loads(manifest_path.read_text())
        if manifest.get("architecture") != DIST_ARCHITECTURE:
            raise ValueError(
                f"manifest architecture {manifest.get('architecture')!r} != {DIST_ARCHITECTURE!r}"
            )
        quantiles = tuple(float(t) for t in manifest["quantile_grid"])
        boosters: dict[float, Any] = {}
        for tau in quantiles:
            path = model_dir / cls._booster_filename(tau)
            if not path.is_file():
                raise FileNotFoundError(f"missing booster file {path}")
            boosters[tau] = lgb.Booster(model_file=str(path))
        known = {
            "schema_version",
            "architecture",
            "quantile_grid",
            "feature_names",
            "extractor_feature_names",
            "params",
            "interval",
            "saved_at",
        }
        return cls(
            quantiles=quantiles,
            feature_names=list(manifest["feature_names"]),
            extractor_feature_names=list(manifest["extractor_feature_names"]),
            params=dict(manifest.get("params") or {}),
            interval=str(manifest.get("interval") or "1h"),
            boosters=boosters,
            manifest={k: v for k, v in manifest.items() if k not in known},
        )


def model_feature_names(extractor_feature_names: list[str]) -> list[str]:
    """The model's input features: full extractor order minus geometry features."""
    return [f for f in extractor_feature_names if f not in GEOMETRY_FEATURES]


# ── Cohort-shadow adapter ─────────────────────────────────────────────────


class DistCohortPredictor:
    """Adapter making :class:`CryptoDistModel` a cohort-shadow predictor.

    Satisfies the ``SingleExpertPredictor`` duck-type the daemon + runner
    consume: ``model_id`` / ``architecture`` / ``lookback`` /
    ``predict(feature_sequence) → object with .probability/.metadata`` /
    ``rolling_tracker``. The daemon scores per contract by asking each
    predictor for ``P(S > boundary)`` at each event boundary (the boundary is
    encoded in the sequence's ``moneyness`` feature = ``ln(spot/boundary)``);
    the event ladder then composes coherent band probabilities. Because this
    model's CDF is boundary-independent (geometry features are NOT model
    inputs), its ``p_above`` ladder is monotone by construction — the
    isotonic step is a no-op and coherence is 100 %.

    ``lookback`` is 1: only the as-of feature row is consumed.
    """

    def __init__(
        self,
        *,
        model_id: str,
        models_root: str | Path = "models",
        model: CryptoDistModel | None = None,
    ) -> None:
        self.model_id = model_id
        self.models_root = Path(models_root)
        self._model = (
            model if model is not None else CryptoDistModel.load(self.models_root / model_id)
        )
        self.architecture = DIST_ARCHITECTURE
        self.lookback = 1
        # No rolling recalibration sidecar for the distributional challenger
        # (band probs come from the CDF, not a binary head). The runner reads
        # this via getattr(..., "rolling_tracker", None) — explicit None.
        self.rolling_tracker = None

        names = self._model.extractor_feature_names
        try:
            self._moneyness_idx = names.index("moneyness")
        except ValueError as exc:  # pragma: no cover — manifest invariant
            raise ValueError(
                "manifest extractor_feature_names has no 'moneyness' — cannot "
                "recover bracket boundaries from daemon sequences"
            ) from exc
        try:
            # Indexed in MODEL feature order (not extractor order) so the
            # column alignment holds even if the two orders ever diverge.
            self._model_feature_idx = [names.index(f) for f in self._model.feature_names]
        except ValueError as exc:
            raise ValueError(
                "manifest feature_names ⊄ extractor_feature_names — corrupt manifest"
            ) from exc

    def validate_against_extractor(self, extractor: Any) -> None:
        """Fail fast if the live extractor's feature order drifted from train time.

        Call at daemon startup (load step). A drifted order would silently
        feed the wrong columns; that must be a load error, not a 0.5 fallback.
        """
        live = list(extractor.feature_names())
        if live != self._model.extractor_feature_names:
            raise ValueError(
                f"extractor feature order drift: live has {len(live)} features, "
                f"manifest has {len(self._model.extractor_feature_names)} "
                "(or same length, different order) — retrain or pin the extractor"
            )

    def predict(self, feature_sequence: np.ndarray) -> Any:
        """P(S > boundary) for the boundary encoded in the sequence's moneyness.

        Mirrors ``SingleExpertPredictor.predict``'s contract: 2D
        ``(lookback, n_features)`` input in the daemon extractor's feature
        order; returns a ``SingleExpertPrediction``.
        """
        from sibyl.domains.crypto.single_expert_predictor import SingleExpertPrediction

        seq = np.asarray(feature_sequence, dtype=float)
        if seq.ndim != 2:
            raise ValueError(
                f"feature_sequence must be 2D (lookback, n_features); got shape {seq.shape}"
            )
        n_expected = len(self._model.extractor_feature_names)
        if seq.shape[1] != n_expected:
            raise ValueError(
                f"feature_sequence has {seq.shape[1]} features; manifest expects {n_expected}"
            )
        row = seq[-1]
        moneyness = float(row[self._moneyness_idx])
        if not np.isfinite(moneyness):
            raise ValueError("moneyness is NaN — boundary unrecoverable from sequence")

        cdf = self._model.predict_cdf(row[self._model_feature_idx])
        # moneyness = ln(spot/strike) ⇒ boundary log-return = −moneyness.
        prob = max(0.0, min(1.0, cdf.p_above(-moneyness)))
        metadata: dict[str, Any] = {
            "model_id": self.model_id,
            "architecture": self.architecture,
            "cohort_version": "dist_v1",
            "raw_probability": prob,
            "calibrated": False,
            "crossing_rate": cdf.crossing_rate,
            "crossing_unstable": cdf.unstable,
        }
        return SingleExpertPrediction(
            probability=prob,
            model_id=self.model_id,
            architecture=self.architecture,
            lookback=self.lookback,
            metadata=metadata,
        )
