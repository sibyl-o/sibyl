"""Festina CSP executor — thin in-process Python cash-secured-put seller.

Replaces the OCaml ``sibyl-dx-paper`` CSP loop (ADR-021 dx-paper review). Reads
conviction directly from Postgres (the authoritative Festina allocation, not
the race-clobbered IPC JSON), computes real signed Black-Scholes greeks, runs
risk gates, and sells cash-secured puts — with a first-class rejection for
every name it skips. v1 is a CSP SELLER ONLY (no wheel / roll / assignment).

PR-1 (this package) is the testable heart: conviction read-model + pure
decision core + real greeks. The impure shell (Alpaca IO, order placement,
ledger, lifecycle) lands in PR-2.
"""

from __future__ import annotations

from sibyl.execution.csp_executor.conviction import (
    AllocationSource,
    Conviction,
    ConvictionSnapshot,
    PgConvictionSource,
    StaleConvictionError,
    build_conviction,
    is_stale,
)
from sibyl.execution.csp_executor.core import (
    BookState,
    ChainData,
    CSPParams,
    Decision,
    OptionQuote,
    OrderIntent,
    Rejection,
    RiskLimits,
    decide,
)
from sibyl.execution.csp_executor.expectancy import (
    CSPTrade,
    ExpectancyReport,
    expectancy_fitness,
    expectancy_report,
    realize_csp_outcome,
    regime_bucketed,
)
from sibyl.execution.csp_executor.greeks import (
    PositionGreeks,
    aggregate_book_greeks,
    short_put_greeks,
)
from sibyl.execution.csp_executor.ledger import (
    JsonlTradeLedger,
    read_closed_trades,
    read_open_lots,
)
from sibyl.execution.csp_executor.ports import (
    BookSource,
    Broker,
    ChainSource,
    Clock,
    ExecResult,
    OrderResult,
    SpotSource,
    SystemClock,
    TradeLedger,
    client_order_id,
)
from sibyl.execution.csp_executor.settlement import (
    OpenLot,
    SettlementParams,
    settle_csp,
    settle_due,
)
from sibyl.execution.csp_executor.shell import FestinaCSPExecutor

__all__ = [
    "BookSource",
    "Broker",
    "ChainSource",
    "Clock",
    "ExecResult",
    "FestinaCSPExecutor",
    "JsonlTradeLedger",
    "OrderResult",
    "SystemClock",
    "TradeLedger",
    "client_order_id",
    "AllocationSource",
    "BookState",
    "CSPParams",
    "ChainData",
    "CSPTrade",
    "Conviction",
    "ConvictionSnapshot",
    "Decision",
    "ExpectancyReport",
    "OpenLot",
    "OptionQuote",
    "OrderIntent",
    "PgConvictionSource",
    "PositionGreeks",
    "Rejection",
    "RiskLimits",
    "SettlementParams",
    "SpotSource",
    "StaleConvictionError",
    "aggregate_book_greeks",
    "build_conviction",
    "decide",
    "expectancy_fitness",
    "expectancy_report",
    "is_stale",
    "read_closed_trades",
    "read_open_lots",
    "realize_csp_outcome",
    "regime_bucketed",
    "settle_csp",
    "settle_due",
    "short_put_greeks",
]
