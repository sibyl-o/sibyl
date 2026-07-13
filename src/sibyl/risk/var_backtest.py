"""Backtest the risk ladder's VaR / CVaR (Expected Shortfall) forecasts.

The production risk stack *predicts* tail risk (`PortfolioRiskAnalyzer.compute_var`
/ `compute_es`, the `CVaRGate`) but nothing has ever checked those predictions
against what actually happened. This module closes that gap: roll a historical-
simulation VaR/ES forecast over a return series and score it with the standard
VaR-backtesting battery —

  * **Kupiec POF** (unconditional coverage): is the breach rate ≈ the nominal
    1−confidence? Too many breaches → VaR too optimistic; too few → too conservative.
  * **Christoffersen independence**: are breaches *clustered* (a sign the model
    doesn't react to volatility) rather than i.i.d.?
  * **Conditional coverage** = POF + independence (χ²₂).
  * **ES backtest**: on breach days, is the average realized loss ≈ the predicted
    ES? (VaR can pass coverage while ES badly under-states the tail.)

The rolling forecast deliberately reuses the SAME percentile convention as the
production `PortfolioRiskAnalyzer` (VaR index `int((n-1)·p)`, ES mean of the worst
`max(1, int(n·p))` returns) so the backtest validates the method actually shipped,
not a textbook idealization.

p-values use closed forms (χ²₁ survival = ``erfc(√(x/2))``; χ²₂ survival =
``exp(−x/2)``) — exact, dependency-free, and identical in src and tests.

Pure + dependency-free (stdlib ``math`` only); the CLI feeds it the paper book's
realized daily returns.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Forecast:
    """One rolling out-of-sample forecast vs the realized next-period return."""

    var: float  # forecast VaR as a POSITIVE loss fraction (e.g. 0.02 = 2%)
    es: float  # forecast ES/CVaR as a positive loss fraction (>= var)
    realized: float  # realized return fraction (negative = loss)

    @property
    def breached(self) -> bool:
        """A breach = realized loss exceeded the VaR forecast (realized < −VaR)."""
        return self.realized < -self.var


@dataclass(frozen=True)
class VarBacktestReport:
    confidence: float
    window: int
    n_obs: int
    n_breaches: int
    expected_breaches: float
    breach_rate: float
    kupiec_lr: float
    kupiec_p: float
    christoffersen_lr: float
    christoffersen_p: float
    cc_lr: float
    cc_p: float
    es_ratio: float | None  # mean realized exceedance / mean predicted ES on breaches
    verdict: str  # "OK" | "MISCALIBRATED" | "INSUFFICIENT_DATA"

    def summary_line(self) -> str:
        es = "n/a" if self.es_ratio is None else f"{self.es_ratio:.2f}"
        return (
            f"var_backtest={self.verdict} conf={self.confidence:g} window={self.window} "
            f"n={self.n_obs} breaches={self.n_breaches}/{self.expected_breaches:.1f} "
            f"rate={self.breach_rate:.3f} kupiec_p={self.kupiec_p:.3f} "
            f"indep_p={self.christoffersen_p:.3f} cc_p={self.cc_p:.3f} es_ratio={es}"
        )


def _chi2_sf_df1(x: float) -> float:
    """Survival function of χ²₁ (exact): P(χ²₁ > x) = erfc(√(x/2))."""
    if x <= 0.0:
        return 1.0
    return math.erfc(math.sqrt(x / 2.0))


def _chi2_sf_df2(x: float) -> float:
    """Survival function of χ²₂ (exact): P(χ²₂ > x) = exp(−x/2)."""
    if x <= 0.0:
        return 1.0
    return math.exp(-x / 2.0)


def historical_var_es(window_returns: Sequence[float], confidence: float) -> tuple[float, float]:
    """VaR + ES (positive loss fractions) from a trailing return window.

    Historical simulation, matching `PortfolioRiskAnalyzer`'s convention exactly:
    VaR uses sorted index ``int((n−1)·p)``; ES averages the worst ``max(1, int(n·p))``
    returns. ``p = 1 − confidence``.
    """
    n = len(window_returns)
    if n == 0:
        return 0.0, 0.0
    p = 1.0 - confidence
    s = sorted(window_returns)
    var_idx = max(0, int((n - 1) * p))
    var = max(0.0, -s[var_idx])
    cut = max(1, int(n * p))
    es = max(0.0, -sum(s[:cut]) / cut)
    return var, max(var, es)  # ES is never below VaR


def rolling_forecasts(
    returns: Sequence[float], *, confidence: float, window: int
) -> list[Forecast]:
    """Walk-forward forecasts: for each t ≥ window, forecast from ``returns[t−window:t]``
    and pair with the realized ``returns[t]`` (strictly out-of-sample — no look-ahead)."""
    out: list[Forecast] = []
    for t in range(window, len(returns)):
        var, es = historical_var_es(returns[t - window : t], confidence)
        out.append(Forecast(var=var, es=es, realized=returns[t]))
    return out


def kupiec_pof(n: int, x: int, p: float) -> tuple[float, float]:
    """Kupiec proportion-of-failures LR test (unconditional coverage).

    H0: the true breach probability equals the nominal ``p`` (= 1−confidence).
    Returns ``(LR, p_value)``; LR ~ χ²₁. A small p_value rejects H0 (mis-calibrated).
    """
    if n == 0:
        return 0.0, 1.0
    pi = x / n
    # Log-likelihoods, with the 0·ln0 = 0 convention.
    ll_null = (n - x) * math.log(1.0 - p) + (x * math.log(p) if x > 0 else 0.0)
    ll_alt = ((n - x) * math.log(1.0 - pi) if x < n else 0.0) + (x * math.log(pi) if x > 0 else 0.0)
    lr = -2.0 * (ll_null - ll_alt)
    lr = max(0.0, lr)  # guard tiny negative from FP
    return lr, _chi2_sf_df1(lr)


def christoffersen_independence(breaches: Sequence[bool]) -> tuple[float, float]:
    """Christoffersen independence LR test — are breaches serially independent?

    Builds the 2-state transition counts (n_ij = #{state i → state j}) and tests
    H0: P(breach | prev breach) = P(breach | prev no-breach). Clustering rejects H0.
    Returns ``(LR, p_value)``; LR ~ χ²₁.
    """
    n00 = n01 = n10 = n11 = 0
    for prev, cur in zip(breaches[:-1], breaches[1:], strict=False):
        if prev and cur:
            n11 += 1
        elif prev and not cur:
            n10 += 1
        elif (not prev) and cur:
            n01 += 1
        else:
            n00 += 1
    n0 = n00 + n01
    n1 = n10 + n11
    total = n0 + n1
    if total == 0 or (n01 + n11) == 0:
        return 0.0, 1.0  # no transitions / no breaches → nothing to reject
    pi01 = n01 / n0 if n0 > 0 else 0.0
    pi11 = n11 / n1 if n1 > 0 else 0.0
    pi = (n01 + n11) / total

    def _x_lnx(count: int, prob: float) -> float:
        return count * math.log(prob) if count > 0 and prob > 0 else 0.0

    ll_null = _x_lnx(n00 + n10, 1.0 - pi) + _x_lnx(n01 + n11, pi)
    ll_alt = (
        _x_lnx(n00, 1.0 - pi01) + _x_lnx(n01, pi01) + _x_lnx(n10, 1.0 - pi11) + _x_lnx(n11, pi11)
    )
    lr = -2.0 * (ll_null - ll_alt)
    lr = max(0.0, lr)
    return lr, _chi2_sf_df1(lr)


def es_exceedance_ratio(forecasts: Sequence[Forecast]) -> float | None:
    """On breach days, mean realized loss ÷ mean predicted ES.

    ≈1 → ES is well-calibrated; >1 → ES under-states the tail (losses on breach days
    are worse than predicted); <1 → over-states. ``None`` if there are no breaches.
    """
    losses, es_vals = [], []
    for f in forecasts:
        if f.breached:
            losses.append(-f.realized)  # positive loss
            es_vals.append(f.es)
    if not losses:
        return None
    mean_es = sum(es_vals) / len(es_vals)
    if mean_es <= 0.0:
        return None
    return (sum(losses) / len(losses)) / mean_es


# An ES ratio is only meaningful with enough breaches to average over; below this
# many it's 1–2 data points of noise and must not drive the verdict.
_MIN_ES_BREACHES = 5


def _classify(
    *,
    n_obs: int,
    min_forecasts: int,
    cc_p: float,
    es_ratio: float | None,
    n_breaches: int,
    es_ratio_threshold: float,
) -> str:
    """Verdict from the battery. MISCALIBRATED if conditional coverage rejects OR
    (with enough breaches) ES badly under-states the tail — so the ES failure the
    coverage tests miss actually flips the verdict, not just the summary line."""
    if n_obs < min_forecasts:
        return "INSUFFICIENT_DATA"
    if cc_p < 0.05:
        return "MISCALIBRATED"
    if es_ratio is not None and n_breaches >= _MIN_ES_BREACHES and es_ratio > es_ratio_threshold:
        return "MISCALIBRATED"  # coverage OK but ES under-states the realized tail
    return "OK"


def backtest_var(
    returns: Sequence[float],
    *,
    confidence: float = 0.95,
    window: int = 60,
    min_forecasts: int = 30,
    es_ratio_threshold: float = 1.5,
) -> VarBacktestReport:
    """Roll a VaR/ES forecast over ``returns`` and score the coverage battery.

    ``window`` trailing returns forecast each out-of-sample point. ``min_forecasts``
    is the floor below which the verdict is INSUFFICIENT_DATA (coverage tests have
    little power on a short sample). Verdict is MISCALIBRATED if conditional coverage
    rejects at 5% (Kupiec OR Christoffersen) OR — with ≥5 breaches — the ES exceedance
    ratio exceeds ``es_ratio_threshold`` (ES under-states the realized tail, the failure
    coverage alone misses); else OK.
    """
    if not 0.0 < confidence < 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence}")
    if window < 2:
        raise ValueError(f"window must be >= 2, got {window}")

    forecasts = rolling_forecasts(returns, confidence=confidence, window=window)
    n = len(forecasts)
    p = 1.0 - confidence
    breaches = [f.breached for f in forecasts]
    x = sum(breaches)

    kupiec_lr, kupiec_p = kupiec_pof(n, x, p)
    ind_lr, ind_p = christoffersen_independence(breaches)
    cc_lr = kupiec_lr + ind_lr
    cc_p = _chi2_sf_df2(cc_lr)
    es_ratio = es_exceedance_ratio(forecasts)

    verdict = _classify(
        n_obs=n,
        min_forecasts=min_forecasts,
        cc_p=cc_p,
        es_ratio=es_ratio,
        n_breaches=x,
        es_ratio_threshold=es_ratio_threshold,
    )

    return VarBacktestReport(
        confidence=confidence,
        window=window,
        n_obs=n,
        n_breaches=x,
        expected_breaches=n * p,
        breach_rate=(x / n) if n else 0.0,
        kupiec_lr=kupiec_lr,
        kupiec_p=kupiec_p,
        christoffersen_lr=ind_lr,
        christoffersen_p=ind_p,
        cc_lr=cc_lr,
        cc_p=cc_p,
        es_ratio=es_ratio,
        verdict=verdict,
    )


def returns_from_nav_history(lookback_days: int = 365) -> list[float]:
    """Daily return fractions from the recorded NAV curve
    (``portfolio_nav_history``), resampled to the last NAV per calendar day.

    Shared by the ``sibyl monitor var-backtest --from-pnl-history`` CLI and the
    nightly ``sibyl-var-backtest`` watch so both score the IDENTICAL series.
    Imports the DB-backed helpers lazily (keeps this module import-light)."""
    from sibyl.monitoring.risk_analytics import PortfolioRiskAnalyzer
    from sibyl.positions import nav

    snaps = nav.history(window_h=lookback_days * 24, limit=1_000_000)
    by_day: dict[str, int] = {}
    for s in snaps:  # oldest-first → last write per calendar day wins
        ts = s.get("ts")
        nav_cents = s.get("nav_cents")
        if ts and nav_cents is not None:  # skip a malformed row, don't crash the watch
            by_day[ts[:10]] = int(nav_cents)
    equity: list[int | float] = [by_day[d] for d in sorted(by_day)]
    return PortfolioRiskAnalyzer.equity_to_returns(equity)


def var_backtest_payload(
    returns: Sequence[float],
    *,
    confidence: float = 0.95,
    window: int = 60,
    min_forecasts: int = 30,
    generated_at: str,
) -> dict:
    """Build the JSON-ready artifact dict for the nightly watch.

    Always delegates to :func:`backtest_var` — it already returns a full report
    with ``verdict="INSUFFICIENT_DATA"`` when the out-of-sample forecast count
    (``len(returns) − window``) is below ``min_forecasts`` (incl. len ≤ window →
    zero forecasts), so every verdict yields the SAME flat payload shape (no
    crash, no thin/fat divergence). A synthesized ``reason`` is added on the
    insufficient path. Pure — all IO/DB lives in the driver script.

    ``base`` is merged LAST so its metadata keys always win even if
    ``VarBacktestReport`` ever grows a colliding field."""
    rep = backtest_var(returns, confidence=confidence, window=window, min_forecasts=min_forecasts)
    base = {
        "generated_at": generated_at,
        "confidence": confidence,
        "window": window,
        "min_forecasts": min_forecasts,
        "n_returns": len(returns),
    }
    payload = {**asdict(rep), **base, "summary_line": rep.summary_line()}
    if rep.verdict == "INSUFFICIENT_DATA":
        payload["reason"] = (
            f"only {rep.n_obs} out-of-sample forecasts from {len(returns)} daily "
            f"returns (need >= {min_forecasts}; window={window})"
        )
    return payload


__all__ = [
    "Forecast",
    "VarBacktestReport",
    "backtest_var",
    "christoffersen_independence",
    "es_exceedance_ratio",
    "historical_var_es",
    "kupiec_pof",
    "returns_from_nav_history",
    "rolling_forecasts",
    "var_backtest_payload",
]
