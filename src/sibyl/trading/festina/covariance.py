"""Shrunk covariance Σ for Festina correlation-aware name sizing.

Supplies the optional ``covariance`` to ``ConvictionAllocator.allocate`` (the
``λ·wᵀΣw`` penalty, PR #991). Two layers:

- :func:`returns_to_covariance` — PURE: date-aligned per-ticker closes →
  Ledoit-Wolf-shrunk Σ as a ``{ticker: {ticker: cov}}`` mapping.
- :func:`build_covariance` — async I/O: fetch recent daily closes, align on the
  common date set, call the pure core.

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

    ``fetch_daily`` returns a ``date`` column of ``datetime``/``pd.Timestamp``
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


async def build_covariance(
    tickers: list[str],
    *,
    fetcher: Any,
    lookback_days: int = 180,
    min_obs: int = 60,
) -> dict[str, dict[str, float]] | None:
    """Fetch recent daily closes for ``tickers`` and build a shrunk Σ, or ``None``.

    Fetches each ticker's daily bars via ``fetcher.fetch_daily(ticker, start, end)``,
    aligns on the intersection of trading dates across ALL tickers, and delegates to
    :func:`returns_to_covariance`. Fail-safe ``None`` (sizing stays correlation-blind)
    if any ticker has no data, fewer than ``min_obs`` common dates exist, or any fetch
    raises — a covariance failure must never break order planning.
    """
    if len(tickers) < 2:
        return None
    end = datetime.now(UTC).date()
    start = end - timedelta(days=lookback_days)

    by_ticker: dict[str, dict[Any, float]] = {}
    try:
        for t in tickers:
            try:
                df = await fetcher.fetch_daily(t, start, end)
            except Exception as exc:  # noqa: BLE001
                logger.warning("covariance: fetch_daily failed for %s: %s", t, exc)
                return None
            if df is None or len(df) == 0 or "date" not in df or "close" not in df:
                logger.info("covariance: no price data for %s — skipping the penalty", t)
                return None
            by_ticker[t] = {
                _as_date(d): float(c) for d, c in zip(df["date"], df["close"], strict=True)
            }
    except Exception as exc:  # noqa: BLE001 — never break order planning on a Σ build
        logger.warning("covariance: build failed: %s", exc)
        return None

    common = set.intersection(*(set(d) for d in by_ticker.values()))
    if len(common) < min_obs + 1:
        logger.info(
            "covariance: only %d common dates across %d names (< %d) — no penalty",
            len(common),
            len(tickers),
            min_obs + 1,
        )
        return None
    ordered = sorted(common)
    aligned = {t: [by_ticker[t][d] for d in ordered] for t in tickers}
    return returns_to_covariance(aligned, min_obs=min_obs)


__all__ = ["build_covariance", "returns_to_covariance"]
