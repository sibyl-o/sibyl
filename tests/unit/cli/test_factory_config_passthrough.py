"""Verify factory passes all schema fields to DirectionalConfig."""

from __future__ import annotations

import dataclasses
from unittest.mock import MagicMock

from sibyl.cli.factory import create_strategy
from sibyl.config.schema import (
    DirectionalStrategyConfig,
    DomainConfig,
    RiskConfig,
    SibylConfig,
    StrategyConfigs,
    TraderConfig,
)
from sibyl.domains.registry import DomainRegistry


def _cfg(**strat_overrides) -> SibylConfig:
    """Create a SibylConfig with custom directional strategy settings."""
    strat = DirectionalStrategyConfig(**strat_overrides)
    return SibylConfig(
        risk=RiskConfig(bankroll_cents=50_000),
        domains={"nfl": DomainConfig(enabled=True, model_dir="/tmp/test")},
        strategies=StrategyConfigs(directional=strat),
        trader=TraderConfig(mode="paper"),
    )


class TestFactoryConfigPassthrough:
    """Verify that schema fields flow through the factory into DirectionalConfig."""

    def test_wasserstein_kelly_flows_through(self):
        """Wasserstein-Kelly config should flow from schema → factory → DirectionalConfig."""
        cfg = _cfg(use_wasserstein_kelly=True, wasserstein_default_radius=0.08)
        strategy = create_strategy("directional", cfg)
        assert strategy._config.use_wasserstein_kelly is True
        assert strategy._config.wasserstein_default_radius == 0.08

    def test_maker_config_flows_through(self):
        """Maker positioning config should flow through."""
        cfg = _cfg(maker_enabled=False, maker_spread_threshold_cents=6)
        strategy = create_strategy("directional", cfg)
        assert strategy._config.maker_enabled is False
        assert strategy._config.maker_spread_threshold_cents == 6

    def test_bias_correction_flows_through(self):
        """Favorite-longshot and YES/NO bias config should flow through."""
        cfg = _cfg(longshot_threshold_cents=20, yes_lowprice_edge_multiplier=3.0)
        strategy = create_strategy("directional", cfg)
        assert strategy._config.longshot_threshold_cents == 20
        assert strategy._config.yes_lowprice_edge_multiplier == 3.0

    def test_expiry_gamma_flows_through(self):
        """Expiry gamma scaler config should flow through."""
        cfg = _cfg(use_expiry_gamma_scaler=True, expiry_min_tte_hours=2.0)
        strategy = create_strategy("directional", cfg)
        assert strategy._config.use_expiry_gamma_scaler is True
        assert strategy._config.expiry_min_tte_hours == 2.0

    def test_calibration_regime_flows_through(self):
        """Calibration regime gate config should flow through."""
        cfg = _cfg(calibration_regime_filter=True, overconfident_scale=0.3)
        strategy = create_strategy("directional", cfg)
        assert strategy._config.calibration_regime_filter is True
        assert strategy._config.overconfident_scale == 0.3

    def test_default_n_effective_flows_through(self):
        """default_n_effective should flow through (schema now defaults to 2000)."""
        cfg = _cfg(default_n_effective=1500.0)
        strategy = create_strategy("directional", cfg)
        assert strategy._config.default_n_effective == 1500.0

    def test_all_schema_fields_passed_to_directional_config(self):
        """Every field in DirectionalStrategyConfig should be passed to DirectionalConfig."""
        from sibyl.trading.directional import DirectionalConfig

        schema_fields = {f.name for f in dataclasses.fields(DirectionalStrategyConfig)}
        config_fields = {f.name for f in dataclasses.fields(DirectionalConfig)}

        # Fields that the factory injects (not from schema)
        injected = {"model_dir", "bankroll_cents", "cost_model"}
        # Fields in schema but not in DirectionalConfig (schema extras)
        schema_only = schema_fields - config_fields

        # Create strategy with all defaults
        cfg = _cfg()
        strategy = create_strategy("directional", cfg)
        dc = strategy._config

        # Verify every schema field that exists in DirectionalConfig
        # has the same value as the schema default
        strat_cfg = cfg.strategies.directional
        for f in dataclasses.fields(DirectionalStrategyConfig):
            if f.name in injected or f.name in schema_only:
                continue
            schema_val = getattr(strat_cfg, f.name)
            config_val = getattr(dc, f.name)
            assert config_val == schema_val, (
                f"Field {f.name!r}: schema={schema_val!r} != config={config_val!r}"
            )


class TestMetaLabelerInjection:
    """Verify factory extracts meta-labeler from domain model."""

    def test_meta_labeler_injected_from_registry(self):
        """Factory should extract meta_labeler from domain model and pass to strategy."""
        cfg = _cfg()

        # Create a mock registry with a plugin that has a meta_labeler
        mock_meta_labeler = MagicMock()
        mock_model = MagicMock()
        mock_model.meta_labeler = mock_meta_labeler

        mock_plugin = MagicMock()
        mock_plugin._model = mock_model

        registry = DomainRegistry()
        registry._plugins["crypto"] = mock_plugin

        strategy = create_strategy("directional", cfg, registry=registry)
        assert strategy._meta_classifier is mock_meta_labeler

    def test_no_meta_labeler_when_model_lacks_it(self):
        """When model has no meta_labeler attribute, strategy gets None."""
        cfg = _cfg()

        mock_model = MagicMock(spec=[])  # No attributes
        mock_plugin = MagicMock()
        mock_plugin._model = mock_model

        registry = DomainRegistry()
        registry._plugins["nfl"] = mock_plugin

        strategy = create_strategy("directional", cfg, registry=registry)
        assert strategy._meta_classifier is None

    def test_no_meta_labeler_without_registry(self):
        """When no registry provided, strategy gets None meta_classifier."""
        cfg = _cfg()
        strategy = create_strategy("directional", cfg, registry=None)
        assert strategy._meta_classifier is None
