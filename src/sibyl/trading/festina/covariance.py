"""Shrunk covariance Σ for Festina correlation-aware name sizing.

Supplies the optional ``covariance`` to ``ConvictionAllocator.allocate`` (the
``λ·wᵀΣw`` penalty, PR #991). Two layers:

- :func:`returns_to_covariance` — PURE: date-aligned per-ticker closes →
  Ledoit-Wolf-shrunk Σ as a ``{ticker: {ticker: cov}}`` mapping.
- :func:`build_covariance_from_store` — reads recent daily closes from the cached
  :class:`EquityDataStore` parquet (NOT a live API), aligns on the common date set,
  calls the pure core.

Σ is sourced from the local price cache **deliberately**: a live per-name fetch over
the candidate set rate-limits the shared brokerage account (Alpaca 429), which would
make the penalty silently inert. The cache is refreshed daily by the ingestion pipeline
and holds years of history, so a ~180-day covariance lookback is always satisfiable
offline — and Σ-building never touches the network on the order path.

Both **fail-safe to ``None``** on any insufficiency/error, so a data gap degrades
sizing to correlation-blind rather than raising or returning a partial matrix. The
allocator's ``_aligned_covariance`` independently re-validates (finite + PSD +
complete-for-candidates), so a bad Σ can never silently mis-size capital.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)


def _as_date(d: Any) -> Any:
    """Normalize a bar timestamp to a calendar date for cross-ticker alignment.

    ``load_prices`` returns a ``date`` column of ``datetime``/``pd.Timestamp``
    objects (``pd.Timestamp`` subclasses ``datetime``). Coercing to ``.date()``
    makes the common-date intersection robust to source type drift and collapses
    any accidental intraday duplicates to one calendar day. Plain ``date`` objects
    pass through unchanged.
    """
    return d.date() if isinstance(d, datetime) else d


def returns_to_covariance(
    aligned_closes: Mapping[str, Sequence[float]], *, min_obs: int = 60
) -> dict[str, dict[str, float]] | None:
    """Ledoit-Wolf-shrunk covariance of the names' simple returns, or ``None``.

    ``aligned_closes`` is ``{ticker: close_series}`` where every series is already
    date-aligned (equal length, same calendar). Fail-safe ``None`` if: < 2 tickers,
    ragged series, fewer than ``min_obs`` returns, non-finite/non-positive closes,
    or the shrinkage estimator errors. Output is symmetric + PSD (Ledoit-Wolf
    guarantees it), so it passes the allocator's covariance guard.
    """
    import numpy as np

    tickers = sorted(aligned_closes)
    if len(tickers) < 2:
        return None
    lengths = {len(aligned_closes[t]) for t in tickers}
    if len(lengths) != 1:
        return None  # ragged input — caller must align first
    if lengths.pop() < min_obs + 1:
        return None

    closes = np.array([list(aligned_closes[t]) for t in tickers], dtype=float)  # (N, T)
    if not np.all(np.isfinite(closes)) or np.any(closes <= 0):
        return None
    rets = closes[:, 1:] / closes[:, :-1] - 1.0  # (N, T-1) simple returns
    if rets.shape[1] < min_obs or not np.all(np.isfinite(rets)):
        return None

    try:
        from sklearn.covariance import LedoitWolf

        cov = LedoitWolf().fit(rets.T).covariance_  # fit wants (samples=T-1, features=N)
    except Exception as exc:  # noqa: BLE001 — fail-safe: no Σ rather than a bad one
        logger.warning("covariance: Ledoit-Wolf fit failed: %s", exc)
        return None

    return {
        ti: {tj: float(cov[i, j]) for j, tj in enumerate(tickers)} for i, ti in enumerate(tickers)
    }


def _nearest_psd(matrix: Any) -> Any:
    """Nearest positive-semidefinite matrix by eigenvalue clipping.

    Symmetrize, clip negative eigenvalues to 0, reconstruct, re-symmetrize. The
    allocator's QP needs a PSD Σ; tail-inflating off-diagonals can push a sample
    matrix slightly indefinite, so we repair rather than let the allocator's guard
    silently reject the matrix (which would make the inflation inert).
    """
    import numpy as np

    sym = 0.5 * (matrix + matrix.T)
    vals, vecs = np.linalg.eigh(sym)
    vals = np.clip(vals, 0.0, None)
    repaired = (vecs * vals) @ vecs.T
    return 0.5 * (repaired + repaired.T)


def tail_inflated_covariance(
    aligned_closes: Mapping[str, Sequence[float]],
    *,
    kappa: float = 0.0,
    min_obs: int = 60,
    tail_config: Any = None,
) -> dict[str, dict[str, float]] | None:
    """Ledoit-Wolf Σ with off-diagonal correlations inflated toward co-movement
    by each pair's empirical **lower-tail (co-crash) dependence** λ_L, or ``None``.

    The Gaussian/linear Σ under-penalizes names that crash *together* without
    being linearly correlated in calm periods. The Festina book is long-only, so
    the risk to penalize is joint downside — the **lower** return tail, not the
    upper (the monitor exposes both; we drive on ``lambda_lower``). For each pair
    (i, j) we estimate λ_L via the (otherwise unused) :class:`TailDependenceMonitor`
    and pull the correlation a ``κ·λ_L`` fraction toward +1::

        r'_ij = r_ij + clip(κ·λ_L_ij, 0, 1) · (1 − r_ij)

    Variances are unchanged; the result is repaired to the nearest PSD matrix.

    ``κ = 0`` returns the base Ledoit-Wolf Σ **byte-identically** (the default,
    so the production path is unaffected until the lever is deliberately turned
    on after an offline FestinaIC backtest). Fail-safe ``None`` mirrors
    :func:`returns_to_covariance`.
    """
    base = returns_to_covariance(aligned_closes, min_obs=min_obs)
    if base is None or kappa <= 0.0:
        return base

    import numpy as np

    from sibyl.monitoring.tail_dependence import TailDependenceConfig, TailDependenceMonitor

    tickers = sorted(aligned_closes)
    closes = np.array([list(aligned_closes[t]) for t in tickers], dtype=float)
    rets = closes[:, 1:] / closes[:, :-1] - 1.0  # (N, T-1), mirrors returns_to_covariance

    sigma = np.array([[base[ti][tj] for tj in tickers] for ti in tickers], dtype=float)
    std = np.sqrt(np.clip(np.diag(sigma), 1e-18, None))
    corr = sigma / np.outer(std, std)

    # use_clayton=False: a pure empirical lower-tail estimate (no scipy Clayton
    # fit per pair); the monitor still computes lambda_lower unconditionally.
    cfg = tail_config or TailDependenceConfig(use_clayton=False)
    n = len(tickers)
    push = np.zeros((n, n))
    for i in range(n):
        for j in range(i + 1, n):
            monitor = TailDependenceMonitor(cfg)
            for a, b in zip(rets[i], rets[j], strict=True):
                monitor.update(float(a), float(b))
            lam_l = monitor.tail_dependence().lambda_lower
            push[i, j] = push[j, i] = float(np.clip(kappa * lam_l, 0.0, 1.0))

    corr_inf = corr + push * (1.0 - corr)
    np.fill_diagonal(corr_inf, 1.0)
    corr_inf = np.clip(corr_inf, -0.999, 0.999)
    np.fill_diagonal(corr_inf, 1.0)

    sigma_inf = _nearest_psd(corr_inf * np.outer(std, std))
    return {
        ti: {tj: float(sigma_inf[i, j]) for j, tj in enumerate(tickers)}
        for i, ti in enumerate(tickers)
    }


def _closes_to_covariance(
    by_ticker: Mapping[str, Mapping[Any, float]], *, min_obs: int, tail_inflation_kappa: float = 0.0
) -> dict[str, dict[str, float]] | None:
    """Intersect the common dates across all tickers, align, → Ledoit-Wolf Σ.

    The per-ticker maps are ``{date: close}``. Fail-safe ``None`` if fewer than 2
    tickers or fewer than ``min_obs`` common trading dates. With
    ``tail_inflation_kappa > 0`` the aligned closes are routed through
    :func:`tail_inflated_covariance`; at ``0`` (default) the path is unchanged.
    """
    if len(by_ticker) < 2:
        return None
    common = set.intersection(*(set(d) for d in by_ticker.values()))
    if len(common) < min_obs + 1:
        logger.info(
            "covariance: only %d common dates across %d names (< %d) — no penalty",
            len(common),
            len(by_ticker),
            min_obs + 1,
        )
        return None
    ordered = sorted(common)
    aligned = {t: [by_ticker[t][d] for d in ordered] for t in by_ticker}
    if tail_inflation_kappa > 0.0:
        return tail_inflated_covariance(aligned, kappa=tail_inflation_kappa, min_obs=min_obs)
    return returns_to_covariance(aligned, min_obs=min_obs)


def build_covariance_from_store(
    tickers: list[str],
    *,
    store: Any,
    lookback_days: int = 180,
    min_obs: int = 60,
    tail_inflation_kappa: float = 0.0,
) -> dict[str, dict[str, float]] | None:
    """Build a shrunk Σ for ``tickers`` from CACHED daily closes, or ``None``.

    Reads each ticker's daily bars via ``store.load_prices(ticker, start=...)`` — the
    local parquet cache, no live API, so it never rate-limits — aligns on the
    intersection of trading dates across ALL tickers, and delegates to
    :func:`returns_to_covariance`. Fail-safe ``None`` (sizing stays correlation-blind)
    if a ticker is absent from the cache, fewer than ``min_obs`` common dates exist, or
    any read raises — a Σ build must never break order planning.

    ``tail_inflation_kappa > 0`` routes through :func:`tail_inflated_covariance`
    (off-diagonals pulled toward co-movement by upper-tail dependence); ``0``
    (default) keeps the plain Ledoit-Wolf Σ.
    """
    if len(tickers) < 2:
        return None
    start = datetime.now(UTC) - timedelta(days=lookback_days)

    by_ticker: dict[str, dict[Any, float]] = {}
    try:
        for t in tickers:
            df = store.load_prices(t, start=start)
            if df is None or len(df) == 0 or "date" not in df or "close" not in df:
                logger.info("covariance: no cached prices for %s — skipping the penalty", t)
                return None
            by_ticker[t] = {
                _as_date(d): float(c) for d, c in zip(df["date"], df["close"], strict=True)
            }
    except Exception as exc:  # noqa: BLE001 — never break order planning on a Σ build
        logger.warning("covariance: store build failed: %s", exc)
        return None

    return _closes_to_covariance(
        by_ticker, min_obs=min_obs, tail_inflation_kappa=tail_inflation_kappa
    )


__all__ = [
    "build_covariance_from_store",
    "returns_to_covariance",
    "tail_inflated_covariance",
]
