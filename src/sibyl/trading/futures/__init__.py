"""Futures-overlay strategies (ADR-003 Phase 1+).

Submodules:
    * tsmom_strategy — Time-Series Momentum (Moskowitz-Ooi-Pedersen 2012)
    * equity_index_beta_hedge — Beta-overlay hedge for the Festina equity book
    * parquet_series_fetcher — ContinuousSeriesFetcher impl reading per-root parquet
"""

from sibyl.trading.futures.equity_index_beta_hedge import (
    EquityIndexBetaHedge,
    EquityIndexBetaHedgeConfig,
)
from sibyl.trading.futures.tsmom_strategy import TSMOMConfig, TSMOMStrategy

__all__ = [
    "EquityIndexBetaHedge",
    "EquityIndexBetaHedgeConfig",
    "TSMOMConfig",
    "TSMOMStrategy",
]
