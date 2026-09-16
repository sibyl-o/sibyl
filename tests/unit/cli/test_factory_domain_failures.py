"""Requested domains must survive construction or fail startup explicitly."""

import pytest

from sibyl.cli.factory import create_domain_registry
from sibyl.config.schema import DomainConfig, SibylConfig


def test_registry_surfaces_missing_production_model(monkeypatch):
    from unittest.mock import Mock

    registry = Mock()
    registry.get_production.return_value = None
    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", lambda: registry)
    config = SibylConfig(domains={"nfl": DomainConfig(enabled=True, model_dir="@production")})

    with pytest.raises(ValueError, match="no production model is registered"):
        create_domain_registry(config)


def test_registry_does_not_swallow_live_independence_guard():
    config = SibylConfig(
        paper_mode=False,
        domains={"nfl": DomainConfig(enabled=True, model_dir="@production")},
    )

    with pytest.raises(ValueError, match="LIVE config"):
        create_domain_registry(config, ["nfl"])


def test_unknown_requested_domain_fails_startup():
    with pytest.raises(ValueError, match="Unknown domain"):
        create_domain_registry(SibylConfig(), ["nfl_typo"])


def test_plugin_configuration_error_preserves_original_cause(monkeypatch):
    def invalid_plugin(*args, **kwargs):
        raise ValueError("feature schema incompatible with deployed model")

    monkeypatch.setattr("sibyl.cli.factory.create_domain_plugin", invalid_plugin)
    with pytest.raises(ValueError, match="feature schema incompatible"):
        create_domain_registry(SibylConfig(), ["mlb"])
