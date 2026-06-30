"""Ironbeam exchange adapter — daemon-free CME futures execution (IBKR alternative).

A ``MarketClient`` + ``FuturesMarketClient`` over the Ironbeam REST v2 API
(stateless Bearer token, no IB Gateway). For Sibyl's futures overlay: execution +
positions/account only — the TSMOM signal stays on the yfinance continuous parquet
(Ironbeam has no historical-bars endpoint). See
[[reference_options_futures_data_sources]].
"""

from __future__ import annotations

from sibyl.exchanges.ironbeam.auth import IronbeamAuth
from sibyl.exchanges.ironbeam.client import IronbeamClient

__all__ = ["IronbeamAuth", "IronbeamClient"]
