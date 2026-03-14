"""Cross-sectional sector momentum model for sector rotation signals.

Ranks sectors by trailing total returns across multiple lookback horizons
and constructs long/short portfolios from the top and bottom performers.
The composite momentum score is a weighted average of cumulative returns
at each lookback window, with optional skip of the most recent month to
avoid short-term reversal effects.

Academic basis:
    Moskowitz, T.J. & Grinblatt, M. (1999). Do Industries Explain
    Momentum? The Journal of Finance, 54(4), 1249-1290.

Usage::

    model = SectorMomentumModel()
    signal = model.compute_signals(sector_returns)
    print(signal.long_sectors)   # top-3 sectors
    print(signal.short_sectors)  # bottom-3 sectors
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd
import structlog

logger = structlog.get_logger(__name__)

_EPSILON = 1e-10
_TRADING_DAYS_PER_MONTH = 21


@dataclass(frozen=True)
class SectorMomentumConfig:
    """Configuration for sector momentum signals.

    Attributes:
        lookback_months: Lookback horizons in months for trailing returns.
        n_long: Number of top-ranked sectors for the long portfolio.
        n_short: Number of bottom-ranked sectors for the short portfolio.
        rebalance_freq: Rebalance cadence label (informational).
        momentum_weights: Per-lookback weights for composite score.  Must
            have the same length as *lookback_months*.
        skip_last_month: If ``True``, skip the most recent 21 trading days
            when computing trailing returns (Jegadeesh & Titman reversal
            avoidance).
    """

    lookback_months: tuple[int, ...] = (1, 3, 6, 12)
    n_long: int = 3
    n_short: int = 3
    rebalance_freq: str = "monthly"
    momentum_weights: tuple[float, ...] = (0.4, 0.3, 0.2, 0.1)
    skip_last_month: bool = True

    def __post_init__(self) -> None:
        if len(self.momentum_weights) != len(self.lookback_months):
            raise ValueError(
                f"momentum_weights length ({len(self.momentum_weights)}) must "
                f"match lookback_months length ({len(self.lookback_months)})"
            )


@dataclass
class SectorMomentumSignal:
    """Result of sector momentum ranking.

    Attributes:
        sector_ranks: Sector → rank mapping (1 = highest momentum).
        long_sectors: Sectors selected for the long portfolio.
        short_sectors: Sectors selected for the short portfolio.
        momentum_scores: Weighted composite momentum score per sector.
        cross_sectional_z: Cross-sectional z-scores of composite scores.
        lookback_returns: Per-sector, per-lookback trailing return.
    """

    sector_ranks: dict[str, int] = field(default_factory=dict)
    long_sectors: list[str] = field(default_factory=list)
    short_sectors: list[str] = field(default_factory=list)
    momentum_scores: dict[str, float] = field(default_factory=dict)
    cross_sectional_z: dict[str, float] = field(default_factory=dict)
    lookback_returns: dict[str, dict[int, float]] = field(default_factory=dict)


class SectorMomentumModel:
    """Cross-sectional sector ranking by trailing returns.

    Implements the industry momentum strategy of Moskowitz & Grinblatt
    (1999): sectors are ranked on composite trailing returns across
    multiple horizons.  The top *n_long* sectors form the long leg and
    the bottom *n_short* sectors form the short leg.

    Parameters
    ----------
    config : SectorMomentumConfig | None
        Configuration.  Uses defaults if ``None``.
    """

    def __init__(self, config: SectorMomentumConfig | None = None) -> None:
        self._config = config or SectorMomentumConfig()

    @property
    def config(self) -> SectorMomentumConfig:
        return self._config

    # -- public API --------------------------------------------------------

    def compute_signals(
        self,
        sector_returns: dict[str, pd.Series] | pd.DataFrame,
    ) -> SectorMomentumSignal:
        """Compute sector momentum signals.

        Args:
            sector_returns: Either a mapping of ``{sector_ticker: Series}``
                of daily returns **or** a :class:`~pandas.DataFrame` whose
                columns are sector tickers and rows are daily returns
                (DatetimeIndex preferred but not required).

        Returns:
            :class:`SectorMomentumSignal` with ranks, long/short lists,
            composite scores, z-scores, and per-lookback returns.
        """
        # Normalize input to dict of Series
        if isinstance(sector_returns, pd.DataFrame):
            returns_dict: dict[str, pd.Series] = {
                col: sector_returns[col] for col in sector_returns.columns
            }
        else:
            returns_dict = dict(sector_returns)

        if not returns_dict:
            logger.warning("sector_momentum_empty_input")
            return SectorMomentumSignal()

        # Per-sector lookback returns and composite score
        all_lookback_returns: dict[str, dict[int, float]] = {}
        composite_scores: dict[str, float] = {}

        for sector, series in returns_dict.items():
            lb_ret: dict[int, float] = {}
            for months in self._config.lookback_months:
                lb_ret[months] = self._compute_trailing_return(series, months)
            all_lookback_returns[sector] = lb_ret
            composite_scores[sector] = self._compute_composite_score(lb_ret)

        # Rank and pick long/short
        ranks = self._rank_sectors(composite_scores)
        z_scores = self._compute_zscore(composite_scores)

        # Sort by rank to pick long/short
        sorted_sectors = sorted(ranks, key=lambda s: ranks[s])
        long_sectors = sorted_sectors[: self._config.n_long]
        short_sectors = sorted_sectors[-self._config.n_short :]
        # short_sectors should be worst first (highest rank number first)
        short_sectors = list(reversed(short_sectors))

        logger.info(
            "sector_momentum_computed",
            n_sectors=len(returns_dict),
            long=long_sectors,
            short=short_sectors,
        )

        return SectorMomentumSignal(
            sector_ranks=ranks,
            long_sectors=long_sectors,
            short_sectors=short_sectors,
            momentum_scores=composite_scores,
            cross_sectional_z=z_scores,
            lookback_returns=all_lookback_returns,
        )

    # -- internals ---------------------------------------------------------

    def _compute_trailing_return(
        self,
        returns: pd.Series,
        months: int,
    ) -> float:
        """Cumulative return over *months* trailing trading days.

        Uses approximately 21 trading days per month.  If
        ``skip_last_month`` is set, the most recent 21 days are excluded
        before computing the window.

        Returns 0.0 when insufficient data is available.
        """
        n_days = months * _TRADING_DAYS_PER_MONTH
        skip = _TRADING_DAYS_PER_MONTH if self._config.skip_last_month else 0

        total_needed = n_days + skip
        if len(returns) < total_needed:
            # Fall back: use whatever is available (no skip if not enough)
            if len(returns) < n_days:
                if len(returns) == 0:
                    return 0.0
                # Use all available data
                window = returns
            else:
                # Enough for the window but not the skip — just use window
                if skip > 0 and len(returns) >= n_days + skip:
                    window = returns.iloc[-(n_days + skip) : -skip]
                else:
                    window = returns.iloc[-n_days:]
        else:
            if skip > 0:
                window = returns.iloc[-(n_days + skip) : -skip]
            else:
                window = returns.iloc[-n_days:]

        # Cumulative return: prod(1 + r_i) - 1
        cum_return = float(np.prod(1.0 + window.values) - 1.0)
        return cum_return

    def _compute_composite_score(
        self,
        lookback_returns: dict[int, float],
    ) -> float:
        """Weighted sum of lookback returns using configured weights."""
        score = 0.0
        for lb_months, weight in zip(
            self._config.lookback_months,
            self._config.momentum_weights,
        ):
            score += weight * lookback_returns.get(lb_months, 0.0)
        return score

    def _rank_sectors(self, scores: dict[str, float]) -> dict[str, int]:
        """Rank sectors by composite score.  Rank 1 = highest score."""
        sorted_items = sorted(scores.items(), key=lambda x: x[1], reverse=True)
        return {sector: rank for rank, (sector, _) in enumerate(sorted_items, 1)}

    def _compute_zscore(self, scores: dict[str, float]) -> dict[str, float]:
        """Cross-sectional z-scores of composite momentum scores."""
        if not scores:
            return {}
        values = np.array(list(scores.values()), dtype=np.float64)
        mu = float(np.mean(values))
        sigma = float(np.std(values, ddof=0))
        if sigma < _EPSILON:
            return {s: 0.0 for s in scores}
        return {s: (v - mu) / sigma for s, v in scores.items()}
