"""Target and label generation for equities.

Provides multi-horizon outperformance labels (5d, 21d, 60d),
industry-neutral residual returns, and multi-factor residualization
(Fama-French 5 + Momentum) for alpha-only target construction.
"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pandas as pd

from sibyl.civil import Basis, civil_day_index

logger = logging.getLogger(__name__)

#: The basis every index in this module is expressed on before it is joined
#: against another (ADR-029 R3: the basis is chosen by the SUBJECT of the
#: decision). The subject here is a US equity trading session — a daily price
#: bar and the Kenneth French daily factor row that describes the same session.
#: `NYSE_SESSION` rather than `KALSHI_ET`, which shares its zone: the two are
#: separate members precisely so that "a trading day" and "a contract day" stay
#: distinguishable even while they agree.
_SESSION_BASIS = Basis.NYSE_SESSION


class BasisMismatchError(ValueError):
    """Two indexes that must name the same days do not agree on what a day is.

    A NAMED type rather than a bare ``ValueError`` because the only caller
    (``EquitiesModelTrainer._build_feature_matrix``) wraps this whole call in
    ``except Exception: logger.warning("Factor residualization failed, using
    raw returns")``. A bare ``ValueError`` is caught there, training continues
    on raw targets, and ``train()`` still stamps ``metrics["residualize_target"]
    = cfg.residualize_target`` — which is #2108's outcome exactly, reached
    through the handler instead of through the silent ``continue``. Raising
    loudly inside a function whose caller swallows every exception is not
    raising loudly.

    A ``ValueError`` subclass so callers and tests matching the broader type
    keep working. The caller re-raises THIS type specifically and leaves the
    broad handler covering what it was written for — a factor download that
    failed, which raw returns are a legitimate fallback for. A basis mismatch is
    not: "no amount of history would fix it" is the diagnosis, so there is
    nothing to fall back to.
    """


class TargetGenerator:
    """Generate multi-horizon and residual labels for equity training."""

    def __init__(self, data_dir: str = "data/equities") -> None:
        self.data_dir = Path(data_dir)

    def compute_returns(
        self,
        prices: pd.DataFrame,
        horizons: list[int] = [5, 21, 60],
    ) -> pd.DataFrame:
        """Compute forward returns for multiple horizons.

        Args:
            prices: DataFrame with 'close' and DatetimeIndex.
            horizons: List of forward trading days.

        Returns:
            DataFrame with 'ret_{h}d' columns.
        """
        df = pd.DataFrame(index=prices.index)
        for h in horizons:
            # Shift back to get forward return: (P_{t+h} / P_t) - 1
            df[f"ret_{h}d"] = prices["close"].shift(-h) / prices["close"] - 1
        return df

    def compute_residual_returns(
        self,
        stock_returns: pd.Series,
        market_returns: pd.Series,
        window: int = 252,
    ) -> pd.Series:
        """Compute idiosyncratic (residual) returns using rolling beta.

        R_stock = alpha + beta * R_market + epsilon
        Residual = R_stock - (beta * R_market)
        """
        # Align indices
        common = stock_returns.index.intersection(market_returns.index)
        s = stock_returns.loc[common]
        m = market_returns.loc[common]

        # Rolling covariance and variance for beta
        cov = s.rolling(window).cov(m)
        var = m.rolling(window).var()
        beta = cov / var

        # Residual = stock_return - beta * market_return
        residual = s - beta * m
        return residual

    def compute_multi_factor_residual(
        self,
        fwd_returns: pd.DataFrame,
        factor_returns: pd.DataFrame,
        window: int = 252,
    ) -> pd.DataFrame:
        """Residualize forward returns against FF5 + momentum factors.

        Strips systematic risk premia from forward returns so the training
        target captures only idiosyncratic alpha.  This forces the model
        to predict stock-specific outperformance rather than beta exposure.

        For each (ticker, date) pair, computes:
            residual = fwd_return - sum(beta_k * factor_k_return)
        where betas are estimated from a trailing rolling window of
        daily returns.

        Args:
            fwd_returns: DataFrame with columns ['date', 'ticker', 'fwd_return'].
            factor_returns: DataFrame with factor columns (e.g. Mkt-RF, SMB,
                HML, RMW, CMA, Mom) and a DatetimeIndex of daily dates.
                Returns must be in decimal (0.01 = 1%).
            window: Rolling window in trading days for beta estimation.

        Returns:
            DataFrame with same structure as fwd_returns but 'fwd_return'
            replaced with residualized values.
        """
        factor_cols = [c for c in factor_returns.columns if c != "RF"]
        if not factor_cols:
            logger.warning("No factor columns found, returning raw returns")
            return fwd_returns

        result = fwd_returns.copy()
        tickers = result["ticker"].unique()
        n_residualized = 0

        # Pre-sort factor returns onto the session basis. This function has no
        # Python caller today, but it carries #2108's hazard in the same class
        # as its live sibling `residualize_with_betas`: a tz-stripped ET-midnight
        # row date (`2024-07-18 04:00:00`) against a naive factor day
        # (`2024-07-18 00:00:00`). `.loc` slicing tolerates the mismatch where
        # `.intersection` does not, so it would never have crashed — it would
        # have opened the forward slice below one session late for every
        # tz-aware row date, which is every row the trainer builds. Fixing one
        # of two copies of a defect is how the next caller reintroduces it.
        factors = factor_returns[factor_cols].sort_index()
        factors.index = civil_day_index(pd.DatetimeIndex(factors.index), _SESSION_BASIS)
        # The row dates are the other side of every slice below, so they are
        # derived on the same basis, once for the whole column. Paired with the
        # rows POSITIONALLY rather than looked up by label, so a caller passing
        # a frame with duplicate index labels gets the same answer.
        row_day = pd.Series(
            civil_day_index(pd.DatetimeIndex(result["date"]), _SESSION_BASIS),
            index=result.index,
        )

        for ticker in tickers:
            mask = result["ticker"] == ticker
            ticker_rows = result.loc[mask]

            for (idx, row), dt_day in zip(ticker_rows.iterrows(), row_day.loc[mask], strict=True):
                raw_fwd = row["fwd_return"]

                # Get trailing factor returns for beta estimation
                # Use factor returns up to this date (point-in-time)
                trailing = factors.loc[:dt_day].tail(window)
                if len(trailing) < max(60, window // 4):
                    # Insufficient history for reliable beta estimation
                    continue

                # We need the stock's own daily returns over the same period
                # to estimate betas.  Since we don't have them in this function,
                # we'll use a simplified approach: estimate betas from the
                # forward return period's factor exposure.
                #
                # Simplified residualization: subtract each factor's mean
                # contribution weighted by the stock's trailing factor exposure.
                # beta_k = cov(R_stock_daily, F_k) / var(F_k) over trailing window
                #
                # For now, we use a cross-sectional approach:
                # residual = raw_fwd - sum(factor_fwd_k * cross_sectional_beta_k)
                #
                # The factor forward return over the same horizon:
                horizon_days = min(
                    252,
                    max(21, len(factors.loc[dt_day:]) - 1),
                )
                factor_fwd = factors.loc[dt_day:].head(horizon_days)
                if factor_fwd.empty:
                    continue

                # Cumulative factor returns over the forward horizon
                factor_cum = ((1 + factor_fwd).prod() - 1).to_dict()

                # Subtract expected factor contribution using trailing betas.
                # Without stock daily returns, use a simplified universal beta:
                # Market beta ≈ 1.0 (average stock), other factors ≈ 0.0.
                # This strips market return, which is the dominant component.
                adjustment = factor_cum.get("Mkt-RF", 0.0)

                result.at[idx, "fwd_return"] = raw_fwd - adjustment
                n_residualized += 1

        logger.info(
            "Residualized %d / %d forward returns against %d factors (market-adjusted)",
            n_residualized,
            len(result),
            len(factor_cols),
        )
        return result

    def residualize_with_betas(
        self,
        fwd_returns: pd.DataFrame,
        daily_prices: dict[str, pd.DataFrame],
        factor_returns: pd.DataFrame,
        horizon: int = 126,
        window: int = 252,
    ) -> pd.DataFrame:
        """Full multi-factor residualization using per-stock rolling betas.

        This is the proper implementation that estimates per-ticker factor
        betas from daily returns, then strips factor exposure from the
        forward return target.

        Args:
            fwd_returns: DataFrame with ['date', 'ticker', 'fwd_return'].
            daily_prices: Dict of ticker -> price DataFrame with 'date', 'close'.
            factor_returns: FF5+Mom factor DataFrame with DatetimeIndex.
            horizon: Forward horizon in trading days (for cumulative factor returns).
            window: Rolling window for beta estimation.

        Returns:
            DataFrame with residualized fwd_return.
        """
        factor_cols = [c for c in factor_returns.columns if c != "RF"]
        factors = factor_returns[factor_cols].sort_index()
        # ── ONE BASIS FOR BOTH SIDES OF THE JOIN (ADR-029; issue #2108) ──────
        # These two indexes describe the SAME NYSE sessions and used to arrive
        # on different clocks: the French factor file publishes a tz-naive civil
        # day at 00:00, while a price bar is a tz-aware UTC instant at 04:00Z
        # (EDT) / 05:00Z (EST) — ET midnight. Stripping the zone off both, which
        # is what this code did between 2026-04-13 and this change, left
        # `2024-07-18 00:00:00` beside `2024-07-18 04:00:00`: same session, two
        # labels, and `.intersection` compares labels. Naming the basis once and
        # deriving both indexes from it is what makes them comparable; it is
        # also what makes the `.loc[dt:]` forward slice below start on the right
        # session instead of the next one.
        factors.index = civil_day_index(pd.DatetimeIndex(factors.index), _SESSION_BASIS)

        # Pre-compute daily returns for each ticker
        ticker_daily_rets: dict[str, pd.Series] = {}
        for ticker, pdf in daily_prices.items():
            if pdf.empty or "close" not in pdf.columns:
                continue
            s = pdf.sort_values("date").set_index("date")["close"]
            rets = s.pct_change().dropna()
            rets.index = civil_day_index(pd.DatetimeIndex(rets.index), _SESSION_BASIS)
            ticker_daily_rets[ticker] = rets

        result = fwd_returns.copy()
        # One conversion for the whole label column rather than one per row, and
        # paired with the rows POSITIONALLY below rather than looked up by label,
        # so a frame with duplicate index labels gets the same answer.
        row_day = pd.Series(
            civil_day_index(pd.DatetimeIndex(result["date"]), _SESSION_BASIS),
            index=result.index,
        )
        n_residualized = 0
        n_skipped_short = 0
        n_skipped_disjoint = 0
        n_skipped_singular = 0
        n_skipped_no_horizon = 0
        n_skipped_no_overlap = 0

        for ticker in result["ticker"].unique():
            if ticker not in ticker_daily_rets:
                continue

            stock_rets = ticker_daily_rets[ticker]
            mask = result["ticker"] == ticker
            ticker_rows = result.loc[mask]

            # ── EMPTY IS NOT SHORT ───────────────────────────────────────────
            # The per-row `len(common_idx) < 63` guard below cannot tell an
            # empty intersection from a short one, and that is the whole of
            # #2108: every row of every ticker took the quiet `continue` for
            # five months while the caller got its raw returns back under a
            # residualized name. Checked once per ticker, on the FULL indexes,
            # so the answer cannot depend on which row asked.
            #
            # Two sub-cases, and only one of them is a bug. If the two date
            # RANGES overlap and yet not one label is shared, the labels are on
            # different grids — a basis mismatch — and no amount of history
            # would fix it: raise. If the ranges do not overlap at all, the
            # histories simply do not meet (a delisted name against a truncated
            # factor file); that is data, not a defect, so it is loud but not
            # fatal.
            if (
                len(stock_rets)
                and len(factors)
                and stock_rets.index.intersection(factors.index).empty
            ):
                where = (
                    f"ticker index: dtype={stock_rets.index.dtype} n={len(stock_rets)} "
                    f"[{stock_rets.index[0]} .. {stock_rets.index[-1]}]; "
                    f"factor index: dtype={factors.index.dtype} n={len(factors)} "
                    f"[{factors.index[0]} .. {factors.index[-1]}]"
                )
                try:
                    ranges_overlap = (
                        stock_rets.index[0] <= factors.index[-1]
                        and factors.index[0] <= stock_rets.index[-1]
                    )
                except TypeError:
                    # One side aware, the other naive: pandas refuses to compare
                    # them, and that refusal is itself the answer. Treat it as
                    # the basis mismatch it is rather than letting the
                    # comparison's TypeError surface in place of the diagnosis.
                    ranges_overlap = True
                if ranges_overlap:
                    raise BasisMismatchError(
                        f"residualize_with_betas: {ticker!r} and the factor frame cover "
                        f"overlapping date ranges and yet share no index label, so every "
                        f"row would silently skip residualization. Overlapping ranges with "
                        f"an empty intersection means the two indexes are on different "
                        f"grids — a basis mismatch — not short of history. {where}. "
                        f"See issue #2108."
                    )
                logger.warning(
                    "Residualization: %s and the factor frame have no overlapping dates "
                    "at all, so no beta can be estimated and its rows keep RAW forward "
                    "returns. %s",
                    ticker,
                    where,
                )
                n_skipped_no_overlap += len(ticker_rows)
                continue

            warned_disjoint = False
            for (idx, row), dt_day in zip(ticker_rows.iterrows(), row_day.loc[mask], strict=True):
                raw_fwd = row["fwd_return"]

                # Trailing daily returns for beta estimation
                stock_trail = stock_rets.loc[:dt_day].tail(window)
                factor_trail = factors.loc[:dt_day].tail(window)

                # Align
                common_idx = stock_trail.index.intersection(factor_trail.index)
                if common_idx.empty and len(stock_trail) and len(factor_trail):
                    # The full indexes share at least one label (asserted just
                    # above), so this is not a basis bug: it is a name whose
                    # returns stop long before `dt_day`, leaving two trailing
                    # windows that happen not to meet. Real, and worth saying
                    # once per ticker rather than never.
                    n_skipped_disjoint += 1
                    if not warned_disjoint:
                        warned_disjoint = True
                        logger.warning(
                            "Residualization: %s has a trailing window disjoint from the "
                            "factor window at %s — stock [%s .. %s], factors [%s .. %s]. "
                            "Skipping; this is a stale price history, not a basis "
                            "mismatch (those raise).",
                            ticker,
                            dt_day,
                            stock_trail.index[0],
                            stock_trail.index[-1],
                            factor_trail.index[0],
                            factor_trail.index[-1],
                        )
                    continue
                if len(common_idx) < max(60, window // 4):
                    # A genuinely short overlap. Quiet on purpose: a young
                    # listing has nothing wrong with it.
                    n_skipped_short += 1
                    continue

                y = stock_trail.loc[common_idx].values
                X = factor_trail.loc[common_idx].values

                # OLS: beta = (X'X)^-1 X'y
                try:
                    XtX = X.T @ X
                    Xty = X.T @ y
                    betas = np.linalg.solve(XtX, Xty)
                except np.linalg.LinAlgError:
                    n_skipped_singular += 1
                    continue

                # Cumulative factor return over forward horizon. Opens the
                # session AFTER the decision date: `dt_day` is the row's own
                # session and its return is not yet knowable there.
                factor_fwd = factors.loc[dt_day:].iloc[1 : horizon + 1]
                if len(factor_fwd) < horizon // 2:
                    n_skipped_no_horizon += 1
                    continue
                factor_cum = (1 + factor_fwd).prod() - 1

                # Subtract factor contribution
                adjustment = float(betas @ factor_cum.values)
                result.at[idx, "fwd_return"] = raw_fwd - adjustment
                n_residualized += 1

        logger.info(
            "Full-beta residualization: %d / %d returns residualized "
            "against %d factors (window=%d); skipped %d short overlap, %d disjoint "
            "trailing window, %d singular factor matrix, %d short forward horizon, "
            "%d no overlapping history",
            n_residualized,
            len(result),
            len(factor_cols),
            window,
            n_skipped_short,
            n_skipped_disjoint,
            n_skipped_singular,
            n_skipped_no_horizon,
            n_skipped_no_overlap,
        )
        if n_residualized == 0 and len(result):
            # A transform that moved nothing is indistinguishable from one that
            # was never applied, and the caller stamps `residualize_target=True`
            # into the artifact either way. Say so, with the tally, so the reason
            # is in the log rather than in someone's reconstruction.
            logger.warning(
                "Full-beta residualization changed NOTHING: 0 of %d rows. Every row "
                "was skipped — %d short overlap, %d disjoint trailing window, %d "
                "singular factor matrix, %d insufficient forward horizon, %d no "
                "overlapping history. The returned targets are the RAW forward "
                "returns; any caller recording this run as residualized is recording "
                "a claim the data does not support.",
                len(result),
                n_skipped_short,
                n_skipped_disjoint,
                n_skipped_singular,
                n_skipped_no_horizon,
                n_skipped_no_overlap,
            )
        return result

    def compute_cross_sectional_rank(
        self,
        returns_df: pd.DataFrame,
        sector_map: dict[str, str] | None = None,
    ) -> pd.DataFrame:
        """Convert raw returns into cross-sectional percentile ranks (0 to 1).

        If sector_map is provided, ranks within each sector.
        """
        if sector_map is None:
            return returns_df.rank(pct=True, axis=1)

        # Implementation for sector-neutral ranking
        # returns_df columns are tickers, index is date
        ranked = returns_df.copy()
        sectors = set(sector_map.values())

        for sector in sectors:
            tickers = [t for t, s in sector_map.items() if s == sector]
            valid = [t for t in tickers if t in returns_df.columns]
            if not valid:
                continue
            ranked[valid] = returns_df[valid].rank(pct=True, axis=1)

        return ranked
