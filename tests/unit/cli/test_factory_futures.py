"""Tests for create_strategy('futures', ...) wiring (Phase B #16, ADR-003 Phase 1).

Substrate-level coverage: ensures the factory wires the TOML
``[strategy.futures]`` block into a :class:`TSMOMStrategy` with the right
config and a no-op series_fetcher in boot mode. The strategy itself is
covered by ``tests/unit/trading/futures/`` — these tests verify only the
factory glue.
"""

from __future__ import annotations

import pytest

from sibyl.cli.factory import create_strategy
from sibyl.config.schema import (
    FuturesStrategyConfig,
    RiskConfig,
    SibylConfig,
    StrategyConfigs,
)
from sibyl.trading.futures.tsmom_strategy import TSMOMStrategy


def _cfg(**futures_overrides) -> SibylConfig:
    futures = FuturesStrategyConfig(enabled=True, **futures_overrides)
    return SibylConfig(
        risk=RiskConfig(bankroll_cents=10_000_000),
        strategies=StrategyConfigs(futures=futures),
    )


class TestCreateFuturesStrategy:
    def test_returns_tsmom_strategy(self):
        strat = create_strategy("futures", _cfg())
        assert isinstance(strat, TSMOMStrategy)
        assert strat.name == "tsmom"

    def test_config_passthrough_lookback(self):
        strat = create_strategy("futures", _cfg(lookback_observations=126))
        assert strat._tsmom_config.lookback_observations == 126

    def test_config_passthrough_enabled_roots(self):
        strat = create_strategy("futures", _cfg(enabled_roots=["ES", "ZN"]))
        assert strat._tsmom_config.enabled_roots == ("ES", "ZN")
        # State dict gets seeded from enabled_roots.
        assert set(strat._states.keys()) == {"ES", "ZN"}

    def test_config_passthrough_vol_target(self):
        strat = create_strategy("futures", _cfg(target_vol_annualized=0.15))
        assert strat._tsmom_config.target_vol_annualized == 0.15

    def test_series_source_none_yields_no_fetcher(self):
        """Boot-smoke mode: no fetcher → strategy emits no signals."""
        strat = create_strategy("futures", _cfg(series_source="none"))
        assert strat._series_fetcher is None

    def test_series_source_parquet_yields_fetcher(self):
        """Parquet mode wires the parquet-backed fetcher closure."""
        strat = create_strategy("futures", _cfg(series_source="parquet"))
        assert strat._series_fetcher is not None
        assert callable(strat._series_fetcher)

    def test_unknown_strategy_still_raises(self):
        """Sanity: 'futures' didn't accidentally swallow other unknowns."""
        with pytest.raises(ValueError, match="Unknown strategy"):
            create_strategy("definitely_not_a_strategy", _cfg())


class TestFuturesStrategyConfigDefaults:
    def test_disabled_by_default(self):
        """Opt-in flag — never auto-runs on a config that didn't set it."""
        assert FuturesStrategyConfig().enabled is False

    def test_default_roots_match_adr_003(self):
        """ES/MES/ZN/ZB/VX per ADR-003 Phase 1 scope."""
        assert FuturesStrategyConfig().enabled_roots == ["ES", "MES", "ZN", "ZB", "VX"]

    def test_default_series_source_is_none(self):
        """Defaults to boot-smoke mode — strategy boots cleanly even
        without data/futures parquet pipeline live yet."""
        assert FuturesStrategyConfig().series_source == "none"

    def test_default_lookback_matches_mop_2012(self):
        """252 trading days = ~12 months per Moskowitz-Ooi-Pedersen."""
        assert FuturesStrategyConfig().lookback_observations == 252
