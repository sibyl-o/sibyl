from sibyl.trading.thompson_selector import ThompsonStrategySelector

__all__ = [
    "CrossExchangeArbConfig",
    "CrossExchangeArbStrategy",
    "ThompsonStrategySelector",
]


def __getattr__(name: str):
    """Lazy import for cross_exchange_arb to avoid circular import.

    The circular chain: trading/__init__ → cross_exchange_arb →
    execution.trade_executor → trading.signal. Deferring the import
    breaks the cycle.
    """
    if name in ("CrossExchangeArbConfig", "CrossExchangeArbStrategy"):
        from sibyl.trading.cross_exchange_arb import (
            CrossExchangeArbConfig,
            CrossExchangeArbStrategy,
        )
        _map = {
            "CrossExchangeArbConfig": CrossExchangeArbConfig,
            "CrossExchangeArbStrategy": CrossExchangeArbStrategy,
        }
        return _map[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
