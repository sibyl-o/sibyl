"""Shared serving-time feature augmentation for the equities batch scorers.

Several scoring loops build a model feature vector DIRECTLY from
``extractor.extract(...)`` rather than going through
``equity_feature_assembly.build_feature_row`` (which the trainer + tournament
scorer use). Those direct builders are:

  * ``cli.equities_cli.rank_impl``            (the ``sibyl rank`` table)
  * ``cli.equities_cli`` portfolio report     (the ``report-equities`` loop)
  * ``cli.equities_cli.score_equities_v7_impl`` (the Festina batch scorer)
  * ``domains.equities.value_portfolio.score_universe`` (the paper-equities flywheel)

The extractor does NOT compute the ``gkx_*`` firm characteristics (~28% of v7
importance) or the earnings-event features (``days_since_earnings``,
``earnings_drift_5d``/``20d``, ``surprise_vs_history``) — those are merged in by
the trainer/assembly. So every direct builder must compute them itself or serve
them as NaN: the present-at-train / NaN-at-serve skew (#548/#559/#560 for gkx,
#1070 for earnings). This module is the SINGLE shared implementation so the four
loops can't drift (the docstrings used to say "keep the two loops in sync" —
this removes the footgun).

All best-effort: a failure leaves the affected features NaN, which the model's
``{fn: features.get(fn, nan)}`` row build already tolerates.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)


def apply_serving_features(
    features: dict[str, Any],
    *,
    prices: pd.DataFrame,
    fund_dict: dict[str, Any] | None,
    ticker: str,
    spy_prices: pd.DataFrame | None,
    store: Any,
    as_of: datetime | None = None,
) -> None:
    """Add ``gkx_*`` + earnings-event features to ``features`` IN PLACE.

    Args:
        features: the extractor's output dict; updated in place (real values
            overwrite the extractor's NaN placeholders for these keys).
        prices: the ticker's full OHLCV history (date + close columns). gkx
            filters internally to ``<= as_of``; the earnings block PIT-filters it.
        fund_dict: latest fundamentals row (for gkx ratios), or None.
        ticker: symbol (for logging + gkx).
        spy_prices: SPY history for gkx market-relative features (beta), or None.
        store: an ``EquityDataStore`` (to load earnings), exposing ``load_earnings``.
        as_of: point-in-time; defaults to now (UTC). All callers serve at now —
            the gkx block uses full ticker prices (correct only when as_of≈now);
            a historical-as_of caller must PIT-filter ``prices`` first (see note
            on the gkx block below).
    """
    as_of = as_of or datetime.now(UTC)

    # gkx_* firm characteristics. NOTE: compute_gkx_features filters SPY (not the
    # ticker's own prices) to <= as_of internally — the ticker price frame is used
    # in FULL. That is correct here because every caller serves at as_of≈now, so
    # full == point-in-time. ⚠ A historical/backtest as_of caller MUST PIT-filter
    # the ticker prices before calling (mirror equity_feature_assembly.py /
    # model._extract_features), else gkx_* would consume post-as_of prices
    # (lookahead). The earnings block below DOES PIT-filter prices.
    try:
        from sibyl.domains.equities.firm_characteristics import compute_gkx_features

        features.update(
            compute_gkx_features(
                prices,
                fund_dict,
                ticker,
                str(pd.Timestamp(as_of).date()),
                spy_prices=spy_prices,
            )
        )
    except Exception:
        logger.debug("gkx computation failed for %s", ticker, exc_info=True)

    # Earnings-event features. The producer does NOT PIT-filter internally and is
    # tz-sensitive, so normalize frames + as_of to tz-naive (the store loads dates
    # tz-aware UTC; a naive-vs-aware compare raises) and PIT-filter earnings AND
    # prices to <= as_of (the FMP parquet carries the next *scheduled* earnings
    # date → last_earn would land in the future → NaN drift / leak). Fail CLOSED.
    try:
        earn_df = store.load_earnings(ticker)
        if not earn_df.empty:
            from sibyl.domains.equities.data.earnings_fetcher import (
                EarningsFetcher,
                naive_dates,
                naive_ts,
            )

            as_of_n = naive_ts(as_of)
            earn_n = naive_dates(earn_df) if "date" in earn_df.columns else earn_df
            prices_n = naive_dates(prices) if "date" in prices.columns else prices
            earn_pit = earn_n[earn_n["date"] <= as_of_n] if "date" in earn_n.columns else earn_n
            prices_pit = (
                prices_n[prices_n["date"] <= as_of_n] if "date" in prices_n.columns else prices_n
            )
            if not earn_pit.empty:
                features.update(
                    EarningsFetcher.compute_earnings_event_signals(
                        earn_pit.to_dict("records"), prices_pit, as_of=as_of_n
                    )
                )
    except Exception:
        logger.debug("earnings-event computation failed for %s", ticker, exc_info=True)


def load_spy_prices(store: Any) -> pd.DataFrame | None:
    """Best-effort SPY history for gkx market-relative features (None on failure)."""
    try:
        spy = store.load_prices("SPY")
        return None if spy.empty else spy
    except Exception:
        return None
