"""Value portfolio construction for buy-and-hold investing.

Takes model cross-sectional rankings and produces a concentrated, quality-filtered,
sector-diversified portfolio suitable for quarterly rebalancing.

Usage:
    builder = ValuePortfolioBuilder()
    portfolio = builder.build(
        scores={"AAPL": 0.85, "MSFT": 0.78, ...},
        quality_data={"AAPL": {"piotroski_f": 7, "altman_z": 4.2}, ...},
        sector_map={"AAPL": "Technology", "MSFT": "Technology", ...},
    )
    # portfolio.holdings = {"AAPL": 0.05, "JNJ": 0.05, ...}  (20 × 5% = 100%)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class ValuePortfolioConfig:
    """Configuration for value portfolio construction."""

    n_positions: int = 20
    max_sector_pct: float = 0.25
    min_piotroski_f: int = 5
    min_altman_z: float = 2.0
    rebalance_threshold: float = 0.15
    equal_weight: bool = True


@dataclass
class ValuePortfolio:
    """Output of portfolio construction."""

    holdings: dict[str, float]  # ticker -> weight (sums to 1.0)
    scores: dict[str, float]  # ticker -> model score (for selected tickers)
    excluded_quality: list[str]  # tickers excluded by quality filter
    excluded_sector: list[str]  # tickers excluded by sector cap
    n_candidates: int  # total tickers scored


class ValuePortfolioBuilder:
    """Construct a concentrated value portfolio from model rankings."""

    def __init__(self, config: ValuePortfolioConfig | None = None) -> None:
        self.config = config or ValuePortfolioConfig()

    def build(
        self,
        scores: dict[str, float],
        quality_data: dict[str, dict] | None = None,
        sector_map: dict[str, str] | None = None,
    ) -> ValuePortfolio:
        """Build portfolio from model scores.

        Args:
            scores: ticker -> model score (higher = better expected return).
            quality_data: ticker -> dict with 'piotroski_f' and 'altman_z' keys.
            sector_map: ticker -> GICS sector name.

        Returns:
            ValuePortfolio with holdings, excluded tickers, and metadata.
        """
        cfg = self.config
        quality_data = quality_data or {}
        sector_map = sector_map or {}

        # Step 1: Quality filter
        excluded_quality = []
        candidates = {}
        for ticker, score in scores.items():
            qd = quality_data.get(ticker, {})
            pf = qd.get("piotroski_f")
            az = qd.get("altman_z")

            # Only filter if quality data is available
            if pf is not None and pf < cfg.min_piotroski_f:
                excluded_quality.append(ticker)
                continue
            if az is not None and az < cfg.min_altman_z:
                excluded_quality.append(ticker)
                continue

            candidates[ticker] = score

        # Step 2: Rank by model score (descending)
        ranked = sorted(candidates.items(), key=lambda x: x[1], reverse=True)

        # Step 3: Select top-N with sector diversification
        selected: list[tuple[str, float]] = []
        excluded_sector: list[str] = []
        sector_counts: dict[str, int] = {}
        max_per_sector = max(1, int(cfg.n_positions * cfg.max_sector_pct))

        for ticker, score in ranked:
            if len(selected) >= cfg.n_positions:
                break
            sector = sector_map.get(ticker, "Unknown")
            count = sector_counts.get(sector, 0)
            if count >= max_per_sector:
                excluded_sector.append(ticker)
                continue
            selected.append((ticker, score))
            sector_counts[sector] = count + 1

        # Step 4: Assign weights
        if not selected:
            holdings = {}
        elif cfg.equal_weight:
            weight = 1.0 / len(selected)
            holdings = {t: weight for t, _ in selected}
        else:
            # Score-weighted: normalize scores to sum to 1.0
            total_score = sum(s for _, s in selected)
            if total_score > 0:
                holdings = {t: s / total_score for t, s in selected}
            else:
                weight = 1.0 / len(selected)
                holdings = {t: weight for t, _ in selected}

        selected_scores = {t: s for t, s in selected}

        logger.info(
            "Value portfolio: %d holdings from %d candidates "
            "(%d excluded quality, %d excluded sector cap)",
            len(holdings),
            len(scores),
            len(excluded_quality),
            len(excluded_sector),
        )

        return ValuePortfolio(
            holdings=holdings,
            scores=selected_scores,
            excluded_quality=excluded_quality,
            excluded_sector=excluded_sector,
            n_candidates=len(scores),
        )

    def should_rebalance(
        self,
        current_holdings: dict[str, float],
        new_scores: dict[str, float],
    ) -> bool:
        """Check if portfolio should be rebalanced based on rank changes.

        Returns True if any current holding has dropped below the rebalance
        threshold in the new rankings.
        """
        if not current_holdings or not new_scores:
            return True

        # Rank new scores
        ranked = sorted(new_scores.items(), key=lambda x: x[1], reverse=True)
        n = len(ranked)
        rank_pct = {t: i / n for i, (t, _) in enumerate(ranked)}

        # Check if any current holding has fallen far in rank
        for ticker in current_holdings:
            pct = rank_pct.get(ticker, 1.0)
            if pct > self.config.rebalance_threshold + (self.config.n_positions / n):
                return True

        return False
