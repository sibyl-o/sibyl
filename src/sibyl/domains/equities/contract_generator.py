"""Generate paper trading tickers for equities.

Unlike sports domains that query Kalshi for active contracts, equities
operates on local parquet data. The scanner checks data availability
(prices, fundamentals) and returns prediction-ready tickers.

Usage:
    from sibyl.domains.equities.contract_generator import generate_equities_contracts

    # Returns tickers ready for prediction
    tickers = generate_equities_contracts(data_dir="data/equities")
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def generate_equities_contracts(
    *,
    data_dir: str = "data/equities",
    max_tickers: int = 20,
) -> list[str]:
    """Return prediction-ready tickers for paper trading.

    Scans the local equity data store for tickers with sufficient
    price and fundamental data. No exchange API needed.

    Args:
        data_dir: Path to equity data directory.
        max_tickers: Maximum tickers to return (top N by data availability).

    Returns:
        List of ticker strings ready for prediction.
    """
    from sibyl.domains.equities.scanner import EquitiesMarketScanner, ScannerConfig

    config = ScannerConfig(data_dir=data_dir)
    scanner = EquitiesMarketScanner(config=config)

    try:
        summary = scanner.scan()
    except Exception:
        logger.warning(
            "Equities contract scan failed, returning empty list",
            exc_info=True,
        )
        return []

    ready = summary.ready_tickers()

    logger.info(
        "Equities scanner found %d/%d prediction-ready tickers (max %d)",
        len(ready),
        summary.total_tickers,
        max_tickers,
    )

    return ready[:max_tickers]
