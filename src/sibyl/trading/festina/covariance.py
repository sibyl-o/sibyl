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


def _closes_to_covariance(
    by_ticker: Mapping[str, Mapping[Any, float]], *, min_obs: int
) -> dict[str, dict[str, float]] | None:
    """Intersect the common dates across all tickers, align, → Ledoit-Wolf Σ.

    The per-ticker maps are ``{date: close}``. Fail-safe ``None`` if fewer than 2
    tickers or fewer than ``min_obs`` common trading dates.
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
    return returns_to_covariance(aligned, min_obs=min_obs)


def build_covariance_from_store(
    tickers: list[str],
    *,
    store: Any,
    lookback_days: int = 180,
    min_obs: int = 60,
) -> dict[str, dict[str, float]] | None:
    """Build a shrunk Σ for ``tickers`` from CACHED daily closes, or ``None``.

    Reads each ticker's daily bars via ``store.load_prices(ticker, start=...)`` — the
    local parquet cache, no live API, so it never rate-limits — aligns on the
    intersection of trading dates across ALL tickers, and delegates to
    :func:`returns_to_covariance`. Fail-safe ``None`` (sizing stays correlation-blind)
    if a ticker is absent from the cache, fewer than ``min_obs`` common dates exist, or
    any read raises — a Σ build must never break order planning.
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

    return _closes_to_covariance(by_ticker, min_obs=min_obs)


__all__ = ["build_covariance_from_store", "returns_to_covariance"]
