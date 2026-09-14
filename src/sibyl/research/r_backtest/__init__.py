"""Strict, research-only R-backtest boundary."""

from sibyl.research.r_backtest.data import (
    BacktestValidationError,
    CorporateAction,
    MarketSession,
    Membership,
    PriceBar,
    StrictDataset,
    load_dataset,
)

__all__ = [
    "BacktestValidationError",
    "CorporateAction",
    "MarketSession",
    "Membership",
    "PriceBar",
    "StrictDataset",
    "load_dataset",
]
