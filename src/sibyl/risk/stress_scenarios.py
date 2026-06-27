"""Multi-asset stress scenario generator.

Generates correlated stress scenarios via three methods:
    1. **Historical replay** — selects worst N-day windows from observed returns.
    2. **Elliptical copula** — fits rank correlations, stresses them toward 1,
       then generates synthetic correlated returns via empirical marginals.
       The dependence structure is a Gaussian copula by default; when an
       :class:`~sibyl.ipc.r_bridge.RBridge` is supplied, a Student-t copula is
       fitted (``copula::tCopula`` in R) so the scenarios carry joint TAIL
       dependence — assets co-crash together, which a Gaussian copula cannot
       represent. Fail-soft: any R-side problem falls back to Gaussian.
    3. **Tail scenarios** — isolates extreme loss days and amplifies them.

Used by risk management to estimate portfolio drawdowns under adverse conditions
and to size positions conservatively when tail risk is elevated. The t-copula
``portfolio_impact`` feeds :meth:`sibyl.risk.tail_risk.CVaRGate.refit_stress_floor`,
so fatter joint tails can tighten the live CVaR gate (not merely the dashboard).

References:
    Embrechts, McNeil & Straumann (2002). "Correlation and dependence in
    risk management: properties and pitfalls."
    Cherubini, Luciano & Vecchiato (2004). "Copula Methods in Finance."
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


def _dcc_stress_corr_enabled() -> bool:
    """SIBYL_DCC_STRESS_CORR — use a DCC time-varying conditional correlation in
    the stress scenarios instead of the static Spearman matrix. Dark by default;
    falls back to Spearman on any degeneracy. (workstream-4)"""
    import os

    return os.environ.get("SIBYL_DCC_STRESS_CORR", "").strip().lower() in ("1", "true", "yes")


# Known historical crisis approximate window sizes (trading days).
# Used as fallback window lengths when replaying named events.
_HISTORICAL_WINDOWS: dict[str, int] = {
    "covid": 20,
    "gfc": 30,
    "dot_com": 25,
}

# Liquid cross-asset basket for the CVaR copula stress floor (equity / size /
# rates / gold / credit) — diverse enough to carry joint-tail co-movement.
DEFAULT_COPULA_BASKET: tuple[str, ...] = ("SPY", "QQQ", "IWM", "TLT", "GLD", "HYG")


def build_basket_returns_matrix(
    *,
    data_dir: str,
    basket: tuple[str, ...] = DEFAULT_COPULA_BASKET,
    lookback_days: int = 180,
    now: Any = None,
    min_history_days: int = 30,
) -> tuple[Any, list[str]] | None:
    """Build a cross-asset daily-returns matrix for the CVaR copula stress floor.

    Loads each basket name's close series from the equities price store, aligns
    on dates, and returns ``(returns_matrix [n_days x n_assets], asset_names)``.
    Returns ``None`` when fewer than 2 names have ``>= min_history_days`` aligned
    history (e.g. the equities price store is empty off-gmk) — the caller then
    leaves the stress floor unchanged. Fail-soft: any error returns ``None``.

    Shared by the live CVaR refit path and the dashboard Risk-Lens panel so both
    build the matrix identically (same basket, lookback, alignment).
    """
    try:
        from datetime import UTC, datetime, timedelta

        import pandas as pd

        from sibyl.domains.equities.data.store import EquityDataStore

        now = now or datetime.now(UTC)
        start = now - timedelta(days=lookback_days)
        store = EquityDataStore(str(data_dir))
        series: dict[str, Any] = {}
        for ticker in basket:
            try:
                df = store.load_prices(ticker, start, now)
            except Exception:  # noqa: BLE001 — missing parquet for this name; skip it, do not abort the basket
                # Debug, not warning: an unbacked ticker in the basket is common
                # and expected — but no longer a silent skip.
                logger.debug("stress basket: no price history for %s; skipping", ticker)
                continue
            if df is None or getattr(df, "empty", True) or "close" not in df:
                continue
            s = df.set_index("date")["close"].astype(float)
            if len(s) >= min_history_days:
                series[ticker] = s
        if len(series) < 2:
            return None
        prices = pd.DataFrame(series).sort_index().dropna()
        returns = prices.pct_change().dropna().to_numpy()
        if returns.shape[0] < min_history_days:
            return None
        return returns, list(prices.columns)
    except Exception:  # noqa: BLE001 — never break the caller on a data error
        logger.debug("build_basket_returns_matrix failed", exc_info=True)
        return None


@dataclass(frozen=True)
class StressConfig:
    """Configuration for the stress scenario generator."""

    n_scenarios: int = 1000
    tail_percentile: float = 0.01  # 1 % tail
    correlation_stress: float = 0.5  # blend toward perfect correlation
    historical_events: tuple[str, ...] = ("covid", "gfc", "dot_com")
    generator: str = "copula"  # "copula", "historical", "tail"

    def __post_init__(self) -> None:
        if self.n_scenarios < 1:
            raise ValueError(f"n_scenarios must be >= 1, got {self.n_scenarios}")
        if not (0.0 < self.tail_percentile < 1.0):
            raise ValueError(f"tail_percentile must be in (0, 1), got {self.tail_percentile}")
        if not (0.0 <= self.correlation_stress <= 1.0):
            raise ValueError(f"correlation_stress must be in [0, 1], got {self.correlation_stress}")


@dataclass
class StressScenario:
    """A single stress scenario with per-asset returns and metadata."""

    returns: np.ndarray  # (n_assets,) stressed return vector
    probability: float
    scenario_type: str  # "historical", "synthetic", "tail"
    severity: float  # 0-1 severity score
    label: str

    def __post_init__(self) -> None:
        self.severity = float(np.clip(self.severity, 0.0, 1.0))


class StressScenarioGenerator:
    """Generate correlated multi-asset stress scenarios.

    Example::

        gen = StressScenarioGenerator(StressConfig(n_scenarios=500))
        scenarios = gen.generate(historical_returns, asset_names)
        impact = gen.portfolio_impact(scenarios, weights={"BTC": 0.6, "ETH": 0.4})
    """

    def __init__(self, config: StressConfig | None = None, seed: int | None = None) -> None:
        self.config = config or StressConfig()
        self._rng = np.random.default_rng(seed)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def generate(
        self,
        historical_returns: np.ndarray,
        asset_names: list[str],
        *,
        rbridge: Any | None = None,
    ) -> list[StressScenario]:
        """Generate stress scenarios using the configured method.

        Args:
            historical_returns: (n_days, n_assets) matrix of daily returns.
            asset_names: Asset name for each column.
            rbridge: Optional :class:`sibyl.ipc.r_bridge.RBridge`. When supplied
                (and the copula generator is active), the dependence structure is
                drawn from a multivariate-t copula fitted in R (heavier joint
                tails); on any failure it falls through to the Gaussian copula.

        Returns:
            List of :class:`StressScenario` instances.
        """
        if historical_returns.size == 0:
            return []

        returns = np.asarray(historical_returns, dtype=np.float64)
        if returns.ndim == 1:
            returns = returns.reshape(-1, 1)

        method = self.config.generator
        if method == "historical":
            return self.historical_replay(returns)
        if method == "tail":
            return self.tail_scenarios(returns, self.config.tail_percentile)
        # default: copula
        return self.copula_scenarios(returns, self.config.n_scenarios, rbridge=rbridge)

    def historical_replay(
        self,
        returns: np.ndarray,
        event: str | None = None,
    ) -> list[StressScenario]:
        """Select worst rolling windows from history as stress scenarios.

        For each named event in ``config.historical_events`` (or a specific
        *event*), the worst window of the appropriate length is selected.  The
        window with the lowest cumulative portfolio return (equal-weight) is
        chosen.

        Args:
            returns: (n_days, n_assets) return matrix.
            event: If given, replay only this event name.

        Returns:
            List of :class:`StressScenario` (one per event).
        """
        if returns.size == 0:
            return []

        returns = np.asarray(returns, dtype=np.float64)
        if returns.ndim == 1:
            returns = returns.reshape(-1, 1)

        events = (event,) if event else self.config.historical_events
        n_days = returns.shape[0]
        scenarios: list[StressScenario] = []

        for ev in events:
            window = _HISTORICAL_WINDOWS.get(ev, 20)
            if n_days < window:
                window = n_days

            # Equal-weight portfolio return per day
            port_returns = returns.mean(axis=1)

            worst_start = 0
            worst_sum = np.inf
            for start in range(n_days - window + 1):
                cum = port_returns[start : start + window].sum()
                if cum < worst_sum:
                    worst_sum = cum
                    worst_start = start

            # All-positive windows aren't stress scenarios — skip
            if worst_sum >= 0:
                continue

            # Average daily return vector over the worst window
            window_returns = returns[worst_start : worst_start + window].mean(axis=0)

            # Severity: normalise by overall std
            overall_std = returns.std()
            if overall_std > 0:
                severity = float(
                    np.clip(abs(window_returns.mean()) / (3.0 * overall_std), 0.0, 1.0)
                )
            else:
                severity = 0.0

            scenarios.append(
                StressScenario(
                    returns=window_returns,
                    probability=1.0 / max(len(events), 1),
                    scenario_type="historical",
                    severity=severity,
                    label=f"historical_{ev}",
                )
            )

        return scenarios

    def copula_scenarios(
        self,
        returns: np.ndarray,
        n: int,
        rbridge: Any | None = None,
    ) -> list[StressScenario]:
        """Generate synthetic scenarios via a Gaussian (or, with ``rbridge``, a
        Student-t) copula.

        Steps:
            1. Compute Spearman rank correlations.
            2. Stress the correlation matrix toward 1.
            3. Draw correlated standard normals.
            4. Back-transform via empirical marginals (quantile mapping).

        Args:
            returns: (n_days, n_assets) return matrix.
            n: Number of scenarios to generate.
            rbridge: Optional :class:`~sibyl.ipc.r_bridge.RBridge`. When supplied
                (and the R ``copula`` package is available), a Student-t copula
                is fitted and its degrees-of-freedom drive a tail-dependent
                multivariate-t draw, giving fatter JOINT tails. When ``None`` or
                on any R-side failure, the Gaussian copula path runs unchanged.

        Returns:
            List of :class:`StressScenario`.
        """
        if returns.size == 0:
            return []

        returns = np.asarray(returns, dtype=np.float64)
        if returns.ndim == 1:
            returns = returns.reshape(-1, 1)

        n_days, n_assets = returns.shape

        # 1. Rank correlation (Spearman) — fall back to identity for 1 asset
        if n_assets == 1:
            corr = np.array([[1.0]])
        else:
            # Rank each column
            ranks = np.empty_like(returns)
            for j in range(n_assets):
                order = returns[:, j].argsort().argsort()
                ranks[:, j] = order / max(n_days - 1, 1)
            corr = np.corrcoef(ranks, rowvar=False)
            # Ensure symmetry
            corr = (corr + corr.T) / 2.0
            np.fill_diagonal(corr, 1.0)

            # workstream-4 (dark, SIBYL_DCC_STRESS_CORR): swap the static Spearman
            # correlation for a DCC time-varying conditional correlation — richer
            # joint co-movement under stress, monotone-safe for the CVaR floor.
            # Falls back to this Spearman matrix on any degeneracy. Off by default.
            if _dcc_stress_corr_enabled():
                from sibyl.risk.dcc import dcc_correlation

                dyn = dcc_correlation(returns)
                if dyn is not None:
                    corr = dyn

        # 2. Stress correlation toward 1
        stressed_corr = self._stress_correlation(corr, self.config.correlation_stress)

        # 3. Cholesky decomposition (with jitter for numerical stability)
        jitter = 1e-8
        for _ in range(5):
            try:
                L = np.linalg.cholesky(stressed_corr + jitter * np.eye(n_assets))
                break
            except np.linalg.LinAlgError:
                jitter *= 10
        else:
            # Last resort: use identity
            L = np.eye(n_assets)

        # Draw correlated standard normals
        z = self._rng.standard_normal((n, n_assets))
        correlated_z = z @ L.T  # (n, n_assets)

        # 4. Back-transform via empirical marginals (shared by both copulas).
        # roadmap Thread C: with an R worker, fit a t-copula and draw the
        # dependence from a multivariate-t (heavier JOINT tails — coincident
        # crashes) instead of the Gaussian copula. On any failure, nu is None and
        # the Gaussian path runs unchanged (no behavior change without rbridge).
        nu = self._fit_t_copula_via_rbridge(returns, rbridge) if rbridge is not None else None
        if nu is not None:
            from scipy.stats import t as student_t

            # Multivariate-t = correlated normal scaled by sqrt(nu / chi2_nu).
            g = self._rng.chisquare(nu, size=n) / nu
            t_samples = correlated_z / np.sqrt(g)[:, None]
            uniform = student_t.cdf(t_samples, df=nu)  # (n, n_assets) in [0, 1]
            scenario_type = "synthetic_t"
        else:
            from scipy.stats import norm  # local import to keep top-level lightweight

            uniform = norm.cdf(correlated_z)  # (n, n_assets) in [0, 1]
            scenario_type = "synthetic"
        sorted_returns = np.sort(returns, axis=0)  # (n_days, n_assets)

        synthetic = np.empty((n, n_assets), dtype=np.float64)
        for j in range(n_assets):
            indices = np.clip((uniform[:, j] * n_days).astype(int), 0, n_days - 1)
            synthetic[:, j] = sorted_returns[indices, j]

        # Build scenarios
        overall_std = returns.std()
        scenarios: list[StressScenario] = []
        for i in range(n):
            ret = synthetic[i]
            if overall_std > 0:
                severity = float(np.clip(abs(ret.mean()) / (3.0 * overall_std), 0.0, 1.0))
            else:
                severity = 0.0
            scenarios.append(
                StressScenario(
                    returns=ret,
                    probability=1.0 / n,
                    scenario_type=scenario_type,
                    severity=severity,
                    label=f"copula_{i}",
                )
            )

        return scenarios

    def _fit_t_copula_via_rbridge(self, returns: np.ndarray, rbridge: Any) -> float | None:
        """Fit a Student-t copula via the R worker and return its degrees of
        freedom ``nu``. On ANY failure (worker absent, ``copula`` missing,
        malformed response, out-of-range ``nu``) returns ``None`` so
        :meth:`copula_scenarios` falls back to the Gaussian copula (the no-R path
        is byte-for-byte unchanged)."""
        if returns.ndim != 2 or returns.shape[1] < 2 or returns.shape[0] < 30:
            return None
        try:
            res = rbridge.fit_copula(returns.tolist())
        except Exception:  # noqa: BLE001 — loud fallback: any R failure -> Gaussian copula (documented)
            logger.warning("R t-copula fit failed; falling back to Gaussian copula", exc_info=True)
            return None
        try:
            nu = float(res["nu"])
        except (KeyError, TypeError, ValueError):
            logger.warning("R copula result malformed (%r); Gaussian fallback", res)
            return None
        # Clamp to a sane t-copula df range; outside it the draw is unstable or
        # indistinguishable from Gaussian, so prefer the Gaussian path.
        if not math.isfinite(nu) or nu < 2.0 or nu > 100.0:
            return None
        return nu

    def tail_scenarios(
        self,
        returns: np.ndarray,
        percentile: float,
    ) -> list[StressScenario]:
        """Extract and amplify extreme loss days as stress scenarios.

        Selects days where the equal-weight portfolio return falls below the
        given percentile, then scales each by a severity multiplier (2x).

        Args:
            returns: (n_days, n_assets) return matrix.
            percentile: Tail percentile threshold (e.g. 0.01 = worst 1%).

        Returns:
            List of :class:`StressScenario`.
        """
        if returns.size == 0:
            return []

        returns = np.asarray(returns, dtype=np.float64)
        if returns.ndim == 1:
            returns = returns.reshape(-1, 1)

        port_returns = returns.mean(axis=1)
        threshold = np.percentile(port_returns, percentile * 100)

        tail_mask = port_returns <= threshold
        tail_days = returns[tail_mask]

        if len(tail_days) == 0:
            return []

        severity_multiplier = 2.0
        overall_std = returns.std()
        scenarios: list[StressScenario] = []

        for i, day_returns in enumerate(tail_days):
            stressed = day_returns * severity_multiplier
            if overall_std > 0:
                severity = float(np.clip(abs(stressed.mean()) / (3.0 * overall_std), 0.0, 1.0))
            else:
                severity = 0.0
            scenarios.append(
                StressScenario(
                    returns=stressed,
                    probability=1.0 / max(len(tail_days), 1),
                    scenario_type="tail",
                    severity=severity,
                    label=f"tail_{i}",
                )
            )

        return scenarios

    def _stress_correlation(
        self,
        corr: np.ndarray,
        stress: float,
    ) -> np.ndarray:
        """Push a correlation matrix toward perfect correlation.

        ``corr_stressed = (1 - stress) * corr + stress * ones``

        where ``ones`` is a matrix of all 1s (perfect positive correlation).
        The diagonal remains 1.

        Args:
            corr: (n, n) correlation matrix.
            stress: Blending weight in [0, 1].  0 = no change, 1 = all correlations = 1.

        Returns:
            Stressed correlation matrix (n, n).
        """
        n = corr.shape[0]
        ones = np.ones((n, n))
        stressed = (1.0 - stress) * corr + stress * ones
        # Ensure diagonal is exactly 1
        np.fill_diagonal(stressed, 1.0)
        return stressed

    def portfolio_impact(
        self,
        scenarios: list[StressScenario],
        weights: dict[str, float],
    ) -> dict[str, float]:
        """Compute portfolio-level impact statistics across scenarios.

        Args:
            scenarios: List of stress scenarios.
            weights: Asset name -> portfolio weight.  Weights are applied
                positionally (first weight to first asset column, etc.).

        Returns:
            Dict with keys: ``worst_case``, ``expected_shortfall``,
            ``var_95``, ``mean_loss``.
        """
        if not scenarios:
            return {
                "worst_case": 0.0,
                "expected_shortfall": 0.0,
                "var_95": 0.0,
                "mean_loss": 0.0,
            }

        w = np.array(list(weights.values()), dtype=np.float64)

        # Compute portfolio return for each scenario
        port_returns: list[float] = []
        for sc in scenarios:
            ret = sc.returns
            # If weight vector is longer/shorter, truncate to min length
            n = min(len(w), len(ret))
            port_ret = float(np.dot(w[:n], ret[:n]))
            port_returns.append(port_ret)

        arr = np.array(port_returns)
        sorted_arr = np.sort(arr)

        # Worst case
        worst_case = float(sorted_arr[0])

        # VaR at 95 % (5th percentile of returns)
        var_95 = float(np.percentile(arr, 5))

        # Expected shortfall = mean of returns below VaR_95
        tail_mask = arr <= var_95
        if tail_mask.any():
            expected_shortfall = float(arr[tail_mask].mean())
        else:
            expected_shortfall = worst_case

        # Mean loss (mean of all negative returns, or 0 if none negative)
        negatives = arr[arr < 0]
        mean_loss = float(negatives.mean()) if len(negatives) > 0 else 0.0

        return {
            "worst_case": worst_case,
            "expected_shortfall": expected_shortfall,
            "var_95": var_95,
            "mean_loss": mean_loss,
        }
