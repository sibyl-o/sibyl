"""Equities domain — Claude-powered equity research and stock selection.

Uses Claude to analyze SEC filings + news, combined with XGBoost for
stock outperformance prediction. Trades via Alpaca (paper or live).
"""

from sibyl.domains.equities.plugin import EquitiesDomainPlugin

__all__ = ["EquitiesDomainPlugin"]
