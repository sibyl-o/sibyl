"""Futures domain plugin (ADR-003 Phase 1).

Surfaces CME / CBOT futures contracts to the trading system. Distinct
from the Kalshi-based NFL/NHL/MLB *futures* (Stanley Cup, Super Bowl
winners) — those are binary prediction-market contracts that happen to
have "futures" in the colloquial name. This package handles the actual
exchange-traded futures product (ES, MES, ZN, VX, …) that
``TSMOMStrategy`` and ``EquityIndexBetaHedge`` operate on.

Signal flow:
  ContractParser.can_handle → DomainPlugin.get_model → 0.5 placeholder
    (futures strategies emit Signals directly via TSMOM / beta-hedge;
     prediction-probability gating is not part of the futures pipeline)
"""

from sibyl.domains.futures.parser import FuturesContractParser
from sibyl.domains.futures.plugin import FuturesDomainPlugin

__all__ = ["FuturesContractParser", "FuturesDomainPlugin"]
