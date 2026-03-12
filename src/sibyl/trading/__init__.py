from sibyl.trading.thompson_selector import ThompsonStrategySelector

__all__ = [
    "ContextualBanditConfig",
    "ContextualStrategySelector",
    "CrossExchangeArbConfig",
    "CrossExchangeArbStrategy",
    "EnsembleConfig",
    "MeanReversionConfig",
    "MeanReversionStrategy",
    "SignalEnsembleStrategy",
    "ThompsonStrategySelector",
]


def __getattr__(name: str):
    """Lazy import for modules that would cause circular imports.

    The circular chain: trading/__init__ -> cross_exchange_arb ->
    execution.trade_executor -> trading.signal. Deferring the import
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

    if name in ("SignalEnsembleStrategy", "EnsembleConfig"):
        from sibyl.trading.signal_ensemble import (
            EnsembleConfig,
            SignalEnsembleStrategy,
        )

        _map = {
            "SignalEnsembleStrategy": SignalEnsembleStrategy,
            "EnsembleConfig": EnsembleConfig,
        }
        return _map[name]

    if name in ("ContextualStrategySelector", "ContextualBanditConfig"):
        from sibyl.trading.contextual_selector import (
            ContextualBanditConfig,
            ContextualStrategySelector,
        )

        _map = {
            "ContextualStrategySelector": ContextualStrategySelector,
            "ContextualBanditConfig": ContextualBanditConfig,
        }
        return _map[name]

    if name in ("MeanReversionConfig", "MeanReversionStrategy"):
        from sibyl.trading.mean_reversion import (
            MeanReversionConfig,
            MeanReversionStrategy,
        )

        _map = {
            "MeanReversionConfig": MeanReversionConfig,
            "MeanReversionStrategy": MeanReversionStrategy,
        }
        return _map[name]

    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
