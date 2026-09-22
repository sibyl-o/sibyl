"""
EVT-based tail risk estimation using Generalized Pareto Distribution.

Fits GPD to daily P&L losses exceeding a threshold (Peaks Over Threshold).
Provides CVaR (Expected Shortfall) at configurable confidence levels.
Used as a risk gate to scale position sizes when portfolio tail risk is elevated.

Reference: McNeil & Frey (2000), "Estimation of tail-related risk measures
for heteroscedastic financial time series."

Two classes:
    TailRiskEstimator -- fits GPD and computes VaR/CVaR from daily returns.
    CVaRGate          -- risk gate that scales/blocks signals based on CVaR.

Usage:
    from sibyl.risk.tail_risk import CVaRGate, TailRiskConfig

    gate = CVaRGate(TailRiskConfig(cvar_confidence=0.95))
    gate.update(daily_returns)
    result = gate.check(signal)
    if not result.approved:
        logger.warning("Blocked by tail risk: %s", result.reason)
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy.stats import genpareto

from sibyl.risk.adaptive_window import AdaptiveWindowSelector
from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)


@dataclass
class TailRiskConfig:
    """Configuration for EVT tail risk estimation."""

    cvar_confidence: float = 0.95  # Confidence level for CVaR
    threshold_quantile: float = 0.90  # POT threshold (top 10% of losses)
    min_observations: int = 30  # Minimum daily returns before fitting
    elevated_cvar_cents: int = 5000  # CVaR above this -> scale to 0.5x
    extreme_cvar_cents: int = 10000  # CVaR above this -> block
    equity_cents: int = 100_000  # Portfolio size for CVaR cents conversion
    window_days: int = 60  # Rolling window for GPD fitting

    # Dynamic refit parameters
    refit_interval_trades: int = 50  # Only refit every N update() calls
    ewma_halflife_days: float = 30.0  # Exponential decay halflife (0 = uniform)
    min_refit_observations: int = 30  # Skip refit if fewer obs than this

    def __post_init__(self) -> None:
        if not (0 < self.cvar_confidence < 1):
            raise ValueError(f"cvar_confidence must be in (0, 1), got {self.cvar_confidence}")
        if not (0 < self.threshold_quantile < 1):
            raise ValueError(f"threshold_quantile must be in (0, 1), got {self.threshold_quantile}")
        if self.min_observations < 1:
            raise ValueError(f"min_observations must be >= 1, got {self.min_observations}")
        if self.elevated_cvar_cents >= self.extreme_cvar_cents:
            raise ValueError(
                f"elevated_cvar_cents ({self.elevated_cvar_cents}) must be < "
                f"extreme_cvar_cents ({self.extreme_cvar_cents})"
            )
        if self.equity_cents <= 0:
            raise ValueError(f"equity_cents must be > 0, got {self.equity_cents}")
        if self.window_days < 1:
            raise ValueError(f"window_days must be >= 1, got {self.window_days}")
        if self.refit_interval_trades < 1:
            raise ValueError(
                f"refit_interval_trades must be >= 1, got {self.refit_interval_trades}"
            )
        if self.min_refit_observations < 1:
            raise ValueError(
                f"min_refit_observations must be >= 1, got {self.min_refit_observations}"
            )


@dataclass
class CVaRCheckResult:
    """Result from CVaR gate check."""

    approved: bool
    scale: float = 1.0
    reason: str = ""
    cvar_cents: int = 0
    is_elevated: bool = False
    is_extreme: bool = False


class TailFitInvariantError(ValueError):
    """A fitted estimator whose POT parameters are impossible.

    Raised by :meth:`TailRiskEstimator.var` when ``fitted`` is True but the
    counts or scale violate ``1 <= n_exceed <= n_total`` / ``scale > 0``. No
    fit path produces that state (``fit``/``fit_weighted`` need >= 3
    exceedances and set ``n_total = len(losses)``; the R path rejects
    ``scale <= 0`` and counts outside ``[1, n]``), so reaching it means
    corrupted state, and a risk gate fails CLOSED on corrupted state:
    :meth:`CVaRGate.check` blocks on it. It subclasses ``ValueError`` so it
    sits with the other "a fit exists but cannot yield the quantity" error
    (shape >= 1), not with "not fitted" (``RuntimeError``), which the gate
    treats as a cold start and passes through.
    """


class TailRiskEstimator:
    """Fits GPD to daily P&L losses and computes VaR/CVaR.

    Uses the Peaks Over Threshold (POT) method:
    1. Convert returns to losses (negate negative returns).
    2. Set threshold at ``threshold_quantile`` of losses.
    3. Fit GPD to exceedances above threshold via MLE.
    4. Compute VaR and CVaR from fitted GPD parameters.
    """

    def __init__(self, config: TailRiskConfig | None = None) -> None:
        self.config = config or TailRiskConfig()
        self._fitted = False
        self._c: float = 0.0  # GPD shape parameter
        self._sigma: float = 0.0  # GPD scale parameter
        self._u: float = 0.0  # POT threshold
        self._n_exceed: int = 0  # Number of exceedances
        self._n_total: int = 0  # Total observations
        # 95% CI on the tail-shape ξ, populated only by the R/EVT path (ADR-008);
        # None when fitted via scipy (which gives a point estimate only).
        self._shape_ci: tuple[float, float] | None = None

    @property
    def fitted(self) -> bool:
        """Whether GPD has been fitted to sufficient data."""
        return self._fitted

    @property
    def shape_ci(self) -> tuple[float, float] | None:
        """95% CI on the tail-shape ξ, or None if fitted via scipy (no CI)."""
        return self._shape_ci

    def fit(self, daily_returns: list[float], *, rbridge: Any | None = None) -> None:
        """Fit GPD to losses exceeding the POT threshold.

        Args:
            daily_returns: List of daily return fractions (e.g. -0.02 = -2%).
                Only negative returns contribute losses.
            rbridge: Optional :class:`sibyl.ipc.r_bridge.RBridge`. When supplied,
                the GPD is fitted via R ``evd::fpot`` (which also yields a
                confidence interval on the tail shape ξ — see :attr:`shape_ci`).
                On ANY failure (worker absent, ``evd`` missing, crash, malformed
                response) this falls through to the scipy path below, unchanged
                — the no-runtime-R guarantee (ADR-008).
        """
        # Convert to losses (positive values)
        losses = [-r for r in daily_returns if r < 0]

        if len(losses) < self.config.min_observations:
            self._fitted = False
            self._shape_ci = None
            logger.debug(
                "TailRiskEstimator: insufficient losses (%d < %d), skipping fit",
                len(losses),
                self.config.min_observations,
            )
            return

        # Optional R/EVT path. Returns True only on a clean fit; otherwise we
        # fall through to the scipy path (fallback guarantee).
        self._shape_ci = None
        if rbridge is not None and self._fit_via_rbridge(losses, rbridge):
            return

        # Sort losses and compute threshold
        losses_sorted = sorted(losses)
        threshold_idx = int(len(losses_sorted) * self.config.threshold_quantile)
        # Clamp to valid range
        threshold_idx = min(threshold_idx, len(losses_sorted) - 2)
        self._u = losses_sorted[threshold_idx]

        # Exceedances above threshold
        exceedances = [loss - self._u for loss in losses_sorted if loss > self._u]

        if len(exceedances) < 3:
            self._fitted = False
            logger.debug(
                "TailRiskEstimator: insufficient exceedances (%d), skipping fit",
                len(exceedances),
            )
            return

        # MLE fit with location fixed at 0 (standard for POT)
        try:
            c, _loc, sigma = genpareto.fit(exceedances, floc=0)
        except Exception:  # noqa: BLE001 — loud fallback: mark unfitted so CVaR callers see the failure
            self._fitted = False
            logger.warning("GPD fit failed", exc_info=True)
            return

        self._c = c
        self._sigma = sigma
        self._n_exceed = len(exceedances)
        self._n_total = len(losses)
        self._fitted = True

        if self._c >= 1.0:
            logger.warning(
                "GPD shape parameter >= 1.0 (%.4f): distribution has infinite mean. "
                "CVaR will be undefined. Consider increasing min_observations or "
                "checking for data quality issues.",
                self._c,
            )

        logger.debug(
            "GPD fit: shape=%.4f, scale=%.4f, threshold=%.6f, exceedances=%d/%d",
            self._c,
            self._sigma,
            self._u,
            self._n_exceed,
            self._n_total,
        )

    def _fit_via_rbridge(self, losses: list[float], rbridge: Any) -> bool:
        """Fit the GPD via R ``evd::fpot``. Returns True on a clean fit, else
        False so :meth:`fit` falls through to the scipy path (ADR-008)."""
        try:
            res = rbridge.fit_evt(
                losses,
                quantile=self.config.cvar_confidence,
                threshold_quantile=self.config.threshold_quantile,
            )
        except Exception:  # noqa: BLE001 — loud fallback: any R failure -> scipy genpareto path (ADR-008)
            logger.warning("R EVT fit failed; falling back to scipy genpareto", exc_info=True)
            return False
        try:
            shape = float(res["shape"])
            scale = float(res["scale"])
            threshold = float(res["threshold"])
            n_exceed = int(res["n_exceedances"])
        except (KeyError, TypeError, ValueError):
            logger.warning("R EVT result malformed (%r); falling back to scipy", res)
            return False
        if not (math.isfinite(shape) and math.isfinite(scale) and scale > 0):
            return False
        if not (1 <= n_exceed <= len(losses)):
            # R's handle_fit_evt refuses n_exc < 10 itself, so this is a malformed
            # payload. Accepting it would leave a "fitted" estimator that var()
            # refuses on every call (TailFitInvariantError) until the next refit;
            # fall back to scipy instead, loudly, like the other malformed cases.
            #
            # `len(losses)` is the right n to compare against, and not a second
            # population: the accept path three lines below sets
            # `self._n_total = len(losses)`, so this is exactly the n that var()
            # will later check `1 <= n_exceed <= n_total` against. The R payload
            # carries no sample size of its own — only shape/scale/threshold/
            # n_exceedances — so there is no other n available to compare with.
            logger.warning(
                "R EVT result has impossible n_exceedances=%d for n=%d; falling back to scipy",
                n_exceed,
                len(losses),
            )
            return False

        self._c = shape
        self._sigma = scale
        self._u = threshold
        self._n_exceed = n_exceed
        self._n_total = len(losses)
        lo, hi = res.get("shape_ci_lo"), res.get("shape_ci_hi")
        self._shape_ci = (float(lo), float(hi)) if lo is not None and hi is not None else None
        self._fitted = True

        if self._c >= 1.0:
            logger.warning(
                "GPD shape >= 1.0 (%.4f) via R: distribution has infinite mean, CVaR undefined",
                self._c,
            )
        logger.debug(
            "GPD fit (R/evd): shape=%.4f ci=%s scale=%.4f threshold=%.6f exceedances=%d/%d",
            self._c,
            self._shape_ci,
            self._sigma,
            self._u,
            self._n_exceed,
            self._n_total,
        )
        return True

    def _shape_ci_via_rbridge(
        self, losses: list[float], rbridge: Any
    ) -> tuple[float, float] | None:
        """The evd shape-xi confidence interval for the EWMA-weighted fit.

        Used by :meth:`fit_weighted` to attach an uncertainty signal without
        disturbing the weighted params. Fail-soft: returns ``None`` on any error
        (R absent, worker crash, malformed/absent CI) — the weighted fit stands.
        """
        try:
            res = rbridge.fit_evt(
                losses,
                quantile=self.config.cvar_confidence,
                threshold_quantile=self.config.threshold_quantile,
            )
            lo, hi = res.get("shape_ci_lo"), res.get("shape_ci_hi")
            if lo is not None and hi is not None:
                return (float(lo), float(hi))
        except Exception:  # noqa: BLE001 — advisory uncertainty signal only; the weighted fit stands
            # Debug, not warning: the shape-CI is a non-blocking enrichment and
            # R is frequently absent — but no longer a silent swallow.
            logger.debug(
                "R EVT shape-CI fetch failed; weighted fit keeps scipy params", exc_info=True
            )
        return None

    @staticmethod
    def _compute_weights(
        n: int,
        halflife: float,
        timestamps: list[float] | None = None,
    ) -> np.ndarray:
        """Exponential decay weights, most recent = largest.

        Args:
            n: Number of observations.
            halflife: EWMA half-life in days.  ``<= 0`` → uniform weights.
            timestamps: Optional POSIX timestamps (seconds since epoch).
                If *None*, assumes uniform 1-day spacing with the last
                element being the most recent.

        Returns:
            Array of length *n* summing to 1.0.
        """
        if halflife <= 0 or n <= 1:
            return np.ones(n) / n
        if timestamps is not None:
            ts = np.array(timestamps, dtype=float)
            age_days = (ts.max() - ts) / 86400.0
        else:
            age_days = np.arange(n - 1, -1, -1, dtype=float)
        raw = np.exp(-np.log(2) * age_days / halflife)
        total = raw.sum()
        if total == 0:
            return np.asarray(np.ones(n) / n)
        return np.asarray(raw / total)

    def fit_weighted(
        self,
        daily_returns: list[float],
        timestamps: list[float] | None = None,
        *,
        rbridge: Any | None = None,
    ) -> None:
        """GPD fit with EWMA sample weights.

        Weights: ``w_i = exp(-ln(2) * age_days / halflife)``
        where ``age_days = (max_timestamp - timestamp_i) / 86400``.

        Falls back to uniform weights if ``halflife <= 0``.

        Pragmatic approach: use weights only for threshold selection
        (weighted quantile), then fit GPD on the (unweighted) exceedances
        above the weighted threshold.

        Args:
            daily_returns: List of daily return fractions (e.g. -0.02 = -2%).
            timestamps: Optional POSIX timestamps aligned 1:1 with *daily_returns*.
        """
        # Convert to losses (positive values), preserving index alignment
        loss_indices = [i for i, r in enumerate(daily_returns) if r < 0]
        losses = [-daily_returns[i] for i in loss_indices]

        if len(losses) < self.config.min_observations:
            self._fitted = False
            logger.debug(
                "fit_weighted: insufficient losses (%d < %d), skipping",
                len(losses),
                self.config.min_observations,
            )
            return

        halflife = self.config.ewma_halflife_days

        # Compute weights for losses only (aligned with loss timestamps)
        if timestamps is not None:
            loss_ts = [timestamps[i] for i in loss_indices]
        else:
            loss_ts = None

        weights = self._compute_weights(len(losses), halflife, loss_ts)

        # Weighted quantile for threshold selection
        sorted_idx = np.argsort(losses)
        sorted_losses = np.array(losses)[sorted_idx]
        sorted_weights = weights[sorted_idx]
        cumw = np.cumsum(sorted_weights)
        threshold_idx = int(np.searchsorted(cumw, self.config.threshold_quantile))
        threshold_idx = min(threshold_idx, len(sorted_losses) - 2)
        self._u = float(sorted_losses[threshold_idx])

        # Exceedances above weighted threshold (unweighted for GPD MLE)
        exceedances = [float(loss - self._u) for loss in sorted_losses if loss > self._u]

        if len(exceedances) < 3:
            self._fitted = False
            logger.debug(
                "fit_weighted: insufficient exceedances (%d), skipping",
                len(exceedances),
            )
            return

        try:
            c, _loc, sigma = genpareto.fit(exceedances, floc=0)
        except Exception:  # noqa: BLE001 — loud fallback: mark unfitted so CVaR callers see the failure
            self._fitted = False
            logger.warning("GPD weighted fit failed", exc_info=True)
            return

        self._c = c
        self._sigma = sigma
        self._n_exceed = len(exceedances)
        self._n_total = len(losses)
        self._fitted = True
        # Keep the EWMA-weighted params (above) as the gate's tail estimate — that
        # behaviour is unchanged. When the R worker is available, additionally
        # capture the evd shape-xi confidence interval (which scipy can't give) as
        # an uncertainty signal. It is fit on the unweighted POT, so it indicates
        # tail-shape uncertainty rather than a CI on the weighted params exactly.
        self._shape_ci = (
            self._shape_ci_via_rbridge(losses, rbridge) if rbridge is not None else None
        )

        if self._c >= 1.0:
            logger.warning(
                "GPD shape parameter >= 1.0 (%.4f) in weighted fit: "
                "distribution has infinite mean.",
                self._c,
            )

        logger.debug(
            "GPD weighted fit: shape=%.4f, scale=%.4f, threshold=%.6f, "
            "exceedances=%d/%d, halflife=%.1fd",
            self._c,
            self._sigma,
            self._u,
            self._n_exceed,
            self._n_total,
            halflife,
        )

    def var(self, confidence: float = 0.95) -> float:
        """Value at Risk at the given confidence level (in return units).

        Args:
            confidence: Confidence level (e.g. 0.95 for 95% VaR).

        Returns:
            VaR as a positive fraction of portfolio (e.g. 0.05 = 5% loss). For
            ``confidence <= 1 - n_exceed/n_total`` the requested quantile lies
            below the POT threshold, outside the model, and the threshold itself
            is returned (see the comment in the body).

        Raises:
            RuntimeError: If estimator has not been fitted.
            TailFitInvariantError: If the fitted counts, scale or shape are
                impossible — ``n_exceed < 1``, ``n_exceed > n_total``, a scale
                that is not finite and positive, or a shape that is not finite.
        """
        if not self._fitted:
            raise RuntimeError("TailRiskEstimator not fitted")

        k, n, sigma, xi = self._n_exceed, self._n_total, self._sigma, self._c
        if not (1 <= k <= n) or not (math.isfinite(sigma) and sigma > 0.0) or not math.isfinite(xi):
            # No IN-REPO fit path produces this (see TailFitInvariantError), so it
            # is corrupted state, and a risk gate fails CLOSED on corrupted state:
            # refuse rather than return a number. On origin/main (which carries no
            # guard here at all) k=0 gave u + 34.5*sigma (xi~0, through the
            # max(tail_prob, 1e-15) below), raised ZeroDivisionError (xi>0) or the
            # GPD endpoint u + sigma/|xi| (xi<0), and n=0 raised — loud or
            # overstated, every case. A 0.0 here would instead read as "no tail
            # risk" through cvar() -> cvar_cents() -> CVaRGate.check() and approve
            # everything.
            #
            # FINITENESS is required, not just positivity, and it is required of
            # the SHAPE as well as the scale. `1 <= k <= n` is NaN-safe for free
            # (every IEEE comparison with NaN is false, so the chain is false and
            # `not False` raises), but the float parameters each needed saying,
            # and each non-finite value fails differently. Measured 2026-09-21:
            #
            #   scale NaN  — `sigma <= 0.0` was False, so the negative form
            #                ADMITTED it. Downstream, cvar_cents is
            #                `max(0, round(...))` and `round(nan)` raises
            #                ValueError, which CVaRGate.check catches one clause
            #                below this error's and blocks — fail-closed, but
            #                labelled "infinite_mean_tail_risk (GPD shape >= 1.0)",
            #                the wrong reason for a corrupt scale.
            #   scale +inf — `inf > 0.0` is True, so positivity alone still admits
            #                it. var() then returns +inf, and `round(inf)` raises
            #                OverflowError, which is NOT a ValueError or a
            #                RuntimeError: it matches NO clause in the gate's
            #                ladder, so the gate RAISES instead of answering.
            #                Strictly worse than the NaN case.
            #   shape NaN  — passes both `abs(xi) < 1e-10` (False) and the
            #                `xi >= 1.0` infinite-mean check (False), reaches the
            #                inversion, and `max(0.0, nan)` returns **0.0** in
            #                CPython because the comparison is false and max keeps
            #                its first argument. That is var() itself emitting the
            #                fail-open "no tail risk" this whole change exists to
            #                eliminate — the most severe of the three.
            #
            # So the conjunction is `isfinite(sigma) and sigma > 0.0` plus
            # `isfinite(xi)`, matching the form the R bridge already uses for the
            # same two quantities (`isfinite(shape) and isfinite(scale) and
            # scale > 0`). Refusing here is also what makes the gate's labels
            # true, rather than merely lucky.
            # The message names the SHAPE too, now that the guard rejects on it.
            # Without it a NaN-shape refusal printed three healthy-looking
            # parameters and omitted the culprit — the same mislabelling this
            # guard exists to stop, one layer out. The `pytest.raises(match=)`
            # calls only see the prefix, so deleting `shape={xi!r}` here left
            # all 157 tests green; the non-finite-shape test now asserts the
            # rendered tail, and deleting it fails three.
            raise TailFitInvariantError(
                f"POT fit invariant violated: n_exceed={k}, n_total={n}, "
                f"scale={sigma!r}, shape={xi!r}"
            )

        # Peaks-over-threshold: P(X > x) = (k/n) * S_u(x) for x > u, where S_u is
        # the GPD survival CONDITIONAL on having exceeded u. Solving
        # P(X > VaR) = 1 - confidence for S_u gives S_u(VaR) = (n/k) * (1 - confidence);
        # both branches below consume tail_prob as S_u and invert it. The same
        # closed form is in the R worker's `handle_fit_evt`
        # (src/sibyl/domains/_shared/r_worker.R) as `ratio <- (n / n_exc) * (1 - q)`,
        # and in the OCaml twin's `var_gpd` (ocaml/lib/risk/cvar_gate.ml) as
        # `Float.of_int n_total /. Float.of_int n_exceed *. (1.0 -. confidence)` —
        # both quoted from origin/main on 2026-09-21, the OCaml side having landed
        # with #2209. Cited by function and expression, not by line: the line this
        # comment first named (cvar_gate.ml:121) was already 148 by the time #2209
        # merged, so the line number rotted inside one working session. The
        # inverted k/n shipped HERE from 2026-04-09 (75693000e) to this fix —
        # issue #2302.
        tail_prob = n / k * (1.0 - confidence)

        # The POT model describes x > u only. When confidence < 1 - k/n the
        # requested quantile lies BELOW the threshold, in the body the GPD never
        # saw: tail_prob exceeds 1 and both branches extrapolate to a value under
        # u (and, through the max() below, down to 0.0). Return the threshold
        # itself — the conservative bound the model can still stand behind;
        # cvar() then reduces to E[X | X > u] = u + sigma/(1 - xi). Not a corner
        # case: with EWMA weighting (fit_weighted, the CVaRGate default) a
        # volatility spike puts the weighted threshold high in the UNWEIGHTED
        # counts, so k/n < 1 - confidence is REACHABLE after one —
        # `test_fit_weighted_after_a_volatility_spike_lands_below_threshold`
        # constructs it. How OFTEN it happens in production is unmeasured, and
        # this comment does not claim it.
        if tail_prob > 1.0:
            return self._u

        if abs(self._c) < 1e-10:
            # Exponential tail (shape ~ 0)
            raw = self._u - self._sigma * math.log(max(tail_prob, 1e-15))
        else:
            raw = float(self._u + (self._sigma / self._c) * (tail_prob ** (-self._c) - 1.0))
        # VaR represents a loss magnitude — must be non-negative
        return max(0.0, raw)

    def cvar(self, confidence: float = 0.95) -> float:
        """Conditional Value at Risk (Expected Shortfall) in return units.

        CVaR = E[Loss | Loss > VaR]. Always >= VaR by definition.

        Args:
            confidence: Confidence level.

        Returns:
            CVaR as a positive fraction of portfolio.

        Raises:
            RuntimeError: If estimator has not been fitted.
            ValueError: If shape parameter >= 1 (infinite mean), or a
                :class:`TailFitInvariantError` (a ``ValueError``) from :meth:`var`.
        """
        if not self._fitted:
            raise RuntimeError("TailRiskEstimator not fitted")

        if self._c >= 1.0:
            raise ValueError(
                f"CVaR undefined for GPD shape >= 1 (got {self._c:.4f}). "
                "Distribution has infinite mean."
            )

        var_val = self.var(confidence)
        return var_val / (1.0 - self._c) + (self._sigma - self._c * self._u) / (1.0 - self._c)

    def cvar_cents(self, confidence: float = 0.95, equity_cents: int = 100_000) -> int:
        """CVaR converted to cents given portfolio equity.

        Args:
            confidence: Confidence level.
            equity_cents: Portfolio value in cents.

        Returns:
            CVaR in cents (always non-negative).
        """
        return max(0, round(self.cvar(confidence) * equity_cents))

    def is_elevated(self, threshold_cents: int = 5000) -> bool:
        """True if CVaR exceeds the elevated threshold."""
        if not self._fitted:
            return False
        cents = self.cvar_cents(self.config.cvar_confidence, self.config.equity_cents)
        return cents > threshold_cents

    def is_extreme(self, threshold_cents: int = 10000) -> bool:
        """True if CVaR exceeds the extreme threshold."""
        if not self._fitted:
            return False
        cents = self.cvar_cents(self.config.cvar_confidence, self.config.equity_cents)
        return cents > threshold_cents

    def summary(self) -> dict:
        """Return a summary of the fitted GPD and risk metrics."""
        if not self._fitted:
            return {"fitted": False}

        invariant_error: str | None = None
        try:
            var95 = self.var(0.95)
            cvar95 = self.cvar(0.95)
            cvar99 = self.cvar(0.99)
        except TailFitInvariantError as exc:
            # This clause must sit ABOVE `except ValueError`, because
            # TailFitInvariantError IS a ValueError: the broad clause below would
            # otherwise report a corrupted fit as three NaNs beside
            # `"fitted": True`, which reads as "the metrics are unavailable"
            # rather than "this estimator's POT parameters are impossible". The
            # one place in the repo where an existing `except ValueError` did
            # swallow the new fail-closed signal — surfaced, not re-raised,
            # because summary() is a diagnostic and must not be the thing that
            # takes a caller down.
            var95 = cvar95 = cvar99 = float("nan")
            invariant_error = str(exc)
        except (RuntimeError, ValueError):
            var95 = cvar95 = cvar99 = float("nan")

        summary: dict = {
            "fitted": True,
            "shape": round(self._c, 6),
            "scale": round(self._sigma, 6),
            "threshold": round(self._u, 6),
            "n_exceedances": self._n_exceed,
            "n_total": self._n_total,
            "var_95": round(var95, 6),
            "cvar_95": round(cvar95, 6),
            "cvar_99": round(cvar99, 6),
        }
        if invariant_error is not None:
            summary["fit_invariant_violated"] = invariant_error
        return summary


def stress_cvar_floor_cents(impact: dict[str, float], equity_cents: int) -> int:
    """Convert a copula-stress portfolio impact into a CVaR floor in cents.

    ``impact`` is the dict returned by
    :meth:`~sibyl.risk.stress_scenarios.StressScenarioGenerator.portfolio_impact`.
    Its ``expected_shortfall`` is a signed fractional portfolio return (negative
    for a loss); this multiplies the loss magnitude by live equity to get a
    cents CVaR floor for :meth:`CVaRGate.apply_stress_floor`. A non-loss, empty,
    or non-finite impact yields 0 (no floor).
    """
    es = impact.get("expected_shortfall", 0.0)
    if not math.isfinite(es) or es >= 0.0 or equity_cents <= 0:
        return 0
    return int(round(abs(es) * equity_cents))


class CVaRGate:
    """Risk gate that scales/blocks signals based on CVaR tail risk.

    Fits GPD to daily returns from DrawdownMonitor and gates signals:
    - Normal: pass through (scale=1.0)
    - Elevated: scale to 0.5x (CVaR above elevated_cvar_cents)
    - Extreme: block (CVaR above extreme_cvar_cents)

    Call ``update(daily_returns)`` daily before checking signals.
    """

    def __init__(
        self,
        config: TailRiskConfig | None = None,
        window_selector: AdaptiveWindowSelector | None = None,
        event_bus: Any | None = None,
        domain: str | None = None,
        rbridge: Any | None = None,
    ) -> None:
        self.config = config or TailRiskConfig()
        self._estimator = TailRiskEstimator(self.config)
        # roadmap: warm R worker (evd) for the GPD tail-shape CI. None = scipy-only
        # (fail-soft). Wired from cli/factory via get_rbridge().
        self._rbridge = rbridge
        self._refit_interval = self.config.refit_interval_trades
        self._ewma_halflife = self.config.ewma_halflife_days
        self._min_refit_obs = self.config.min_refit_observations
        self._trade_count: int = 0
        self._timestamps: list[float] = []
        self._daily_returns: list[float] = []
        self._window_selector = window_selector
        # Audit R-RISK-1: optional event bus for sibyl_events writes on
        # non-approved (extreme tail risk) trips. Mirrors KillSwitch + the
        # PositionLimits pattern. Optional so callers without a bus injected
        # keep working unchanged.
        self._event_bus = event_bus
        self._domain = domain
        # Live equity for cents-threshold conversion (updated by update_equity()).
        # Seeded from config so callers that never call update_equity() are
        # unaffected — fixes D8 (static equity_cents frozen at construction).
        self._equity_cents: int = self.config.equity_cents
        # Optional CVaR floor (cents) from cross-asset copula stress
        # (StressScenarioGenerator + t-copula). The gate thresholds on
        # max(historical-GPD CVaR, this floor), so fatter joint-tail
        # co-movement can only TIGHTEN the gate, never loosen it. 0 = no floor
        # (the default) → behaviour identical to the floor-unaware gate. Set via
        # apply_stress_floor()/refit_stress_floor().
        self._stress_cvar_floor_cents: int = 0

    @property
    def estimator(self) -> TailRiskEstimator:
        """Direct access to the underlying estimator."""
        return self._estimator

    def update_equity(self, equity_cents: int) -> None:
        """Update the portfolio equity used for CVaR cents-threshold conversion.

        Call this whenever the kill switch reports a new equity value so the
        elevated/extreme thresholds stay proportional to actual portfolio size.
        The config default is preserved when this is never called (D8).

        Args:
            equity_cents: Current portfolio value in cents (must be > 0;
                non-positive values are ignored with a warning).
        """
        if equity_cents <= 0:
            logger.warning(
                "CVaRGate.update_equity: ignoring non-positive value %d",
                equity_cents,
            )
            return
        self._equity_cents = equity_cents

    def apply_stress_floor(self, cents: int) -> None:
        """Set the cross-asset stress CVaR floor (cents).

        The gate thresholds on ``max(historical-GPD CVaR, floor)``, so this can
        only ever push the effective CVaR UP — fatter joint-tail co-movement
        tightens the gate, it never loosens it. Negative values are clamped to
        0 (no floor). Pass 0 to clear a previously-set floor.
        """
        self._stress_cvar_floor_cents = max(0, int(cents))

    def refit_stress_floor(
        self,
        returns_matrix: Any,
        weights: dict[str, float],
        *,
        rbridge: Any | None = None,
    ) -> int:
        """Recompute the stress CVaR floor from a cross-asset return matrix.

        Runs :class:`~sibyl.risk.stress_scenarios.StressScenarioGenerator` over
        ``returns_matrix`` (n_days × n_assets) and converts the portfolio
        expected-shortfall into a cents floor via the current live equity.
        When ``rbridge`` is supplied the generator fits a Student-t copula
        (tail-dependent); without it the floor falls back to the Gaussian
        copula. This is the live producer for :meth:`apply_stress_floor` — call
        it on the same cadence as :meth:`update`.

        Fail-soft: any error (missing scipy, degenerate matrix, R worker down)
        leaves the floor unchanged and returns the current value, so the risk
        hot path can never be broken by the stress computation.

        Returns the floor in cents that is now in effect.
        """
        try:
            import numpy as np

            from sibyl.risk.stress_scenarios import StressScenarioGenerator

            mat = np.asarray(returns_matrix, dtype=np.float64)
            if mat.ndim != 2 or mat.size == 0 or not weights:
                return self._stress_cvar_floor_cents
            gen = StressScenarioGenerator()
            scenarios = gen.generate(mat, list(weights.keys()), rbridge=rbridge)
            impact = gen.portfolio_impact(scenarios, weights)
            floor = stress_cvar_floor_cents(impact, self._equity_cents)
            self.apply_stress_floor(floor)
        except Exception:  # noqa: BLE001 — must never crash the risk path
            logger.warning("CVaRGate.refit_stress_floor failed; floor unchanged", exc_info=True)
        return self._stress_cvar_floor_cents

    def update(
        self,
        daily_returns: list[float],
        timestamps: list[float] | None = None,
        *,
        regime: str | None = None,
        vol_percentile: float | None = None,
    ) -> None:
        """Store returns, refit only every ``refit_interval`` calls.

        When EWMA halflife is enabled (> 0), uses :meth:`TailRiskEstimator.fit_weighted`
        so that the POT threshold adapts to recent volatility regime changes.

        Args:
            daily_returns: Full history of daily returns (will be windowed internally).
            timestamps: Optional POSIX timestamps aligned 1:1 with *daily_returns*.
            regime: Current regime label for adaptive window (e.g. ``"bull"``, ``"bear"``).
            vol_percentile: Volatility percentile in [0, 1] for adaptive window.
        """
        self._daily_returns = daily_returns
        if timestamps is not None:
            self._timestamps = timestamps
        self._trade_count += 1

        # Always attempt refit on first call (cold start), otherwise gate by interval
        if self._estimator.fitted and self._trade_count % self._refit_interval != 0:
            return  # Skip refit this cycle

        # Determine effective window size
        if self._window_selector is not None:
            rec = self._window_selector.recommend(
                regime=regime,
                vol_percentile=vol_percentile,
            )
            effective_window = rec.window_size
        else:
            effective_window = self.config.window_days

        # Trim to rolling window
        window = daily_returns[-effective_window:]

        if len(window) < self._min_refit_obs:
            return  # Not enough data to refit

        if self._ewma_halflife > 0:
            ts_window = self._timestamps[-effective_window:] if self._timestamps else None
            self._estimator.fit_weighted(window, ts_window, rbridge=self._rbridge)
        else:
            self._estimator.fit(window, rbridge=self._rbridge)

    def check(self, signal: Signal) -> CVaRCheckResult:
        """Check if signal should be scaled/blocked due to tail risk.

        Args:
            signal: The trade signal to evaluate.

        Returns:
            CVaRCheckResult with approval status and scaling.
        """
        # When the historical GPD estimator has no fit yet, the gate is normally
        # a pass-through (cold start). But a cross-asset copula stress FLOOR is
        # derived independently of the GPD, so it must still be able to gate even
        # cold. Preserve the exact legacy cold-start behaviour when no floor is
        # set (the default).
        if not self._estimator.fitted:
            if self._stress_cvar_floor_cents <= 0:
                return CVaRCheckResult(approved=True, scale=1.0, reason="cold_start")
            cvar_cents = 0
        else:
            try:
                cvar_cents = self._estimator.cvar_cents(
                    self.config.cvar_confidence,
                    self._equity_cents,  # D8: live equity, not the static config seed
                )
            except TailFitInvariantError as exc:
                # The estimator claims a fit whose POT counts/scale are impossible
                # (corrupted state — no fit path produces it). Not the not-fitted
                # cold start handled below: fail closed, and say why.
                logger.error("CVaR gate: %s; blocking signal", exc)
                result = CVaRCheckResult(
                    approved=False,
                    scale=0.0,
                    reason=f"tail_fit_invalid: {exc}",
                    is_extreme=True,
                )
                self._publish_breach(signal, result)
                return result
            except ValueError:
                # shape >= 1.0 → infinite mean → extreme tail risk, block
                logger.warning("CVaR undefined (shape >= 1.0), blocking signal")
                result = CVaRCheckResult(
                    approved=False,
                    scale=0.0,
                    reason="infinite_mean_tail_risk (GPD shape >= 1.0)",
                    is_extreme=True,
                )
                self._publish_breach(signal, result)
                return result
            except RuntimeError:
                # Estimator reports not-fitted mid-call. Fall through on the
                # stress floor alone if one is set, else cold-start pass.
                if self._stress_cvar_floor_cents <= 0:
                    return CVaRCheckResult(approved=True, scale=1.0, reason="cvar_not_fitted")
                cvar_cents = 0

        # Take the more conservative of the historical-GPD CVaR and the
        # cross-asset copula stress floor. With no floor set (default 0) this is
        # a no-op; otherwise joint-tail co-movement can only tighten the gate.
        cvar_cents = max(cvar_cents, self._stress_cvar_floor_cents)

        if cvar_cents >= self.config.extreme_cvar_cents:
            result = CVaRCheckResult(
                approved=False,
                scale=0.0,
                reason=(
                    f"extreme_tail_risk: CVaR={cvar_cents} >= {self.config.extreme_cvar_cents}"
                ),
                cvar_cents=cvar_cents,
                is_extreme=True,
            )
            self._publish_breach(signal, result, value=float(cvar_cents))
            return result

        if cvar_cents >= self.config.elevated_cvar_cents:
            return CVaRCheckResult(
                approved=True,
                scale=0.5,
                reason=(
                    f"elevated_tail_risk: CVaR={cvar_cents} >= {self.config.elevated_cvar_cents}"
                ),
                cvar_cents=cvar_cents,
                is_elevated=True,
            )

        return CVaRCheckResult(
            approved=True,
            scale=1.0,
            cvar_cents=cvar_cents,
        )

    def _publish_breach(
        self,
        signal: Signal,
        result: CVaRCheckResult,
        *,
        value: float | None = None,
    ) -> None:
        """Publish a CVaR-extreme trip to ``sibyl_events`` (audit R-RISK-1).

        Mirrors :meth:`PositionLimits._publish_breach`. Best-effort — exceptions
        in the bus call are swallowed so a degraded PG can't break the
        risk-decision hot path.
        """
        if self._event_bus is None:
            return
        try:
            trace_id = None
            meta = signal.metadata or {}
            if isinstance(meta, dict):
                tid = meta.get("trace_id")
                if isinstance(tid, str) and tid:
                    trace_id = tid
            self._event_bus.publish_risk_breach(
                gate="cvar",
                layer="extreme_tail_risk" if result.is_extreme else "elevated_tail_risk",
                reason=result.reason or "cvar_breach",
                contract_id=getattr(signal, "contract_id", None),
                value=value,
                threshold=float(self.config.extreme_cvar_cents),
                domain=self._domain,
                trace_id=trace_id,
            )
        except Exception:  # noqa: BLE001 — must never crash the risk path
            logger.warning(
                "CVaRGate: publish_risk_breach failed",
                exc_info=True,
            )
