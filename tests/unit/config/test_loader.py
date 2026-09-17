"""Tests for TOML config loader."""

from __future__ import annotations

import pytest

from sibyl.config.loader import (
    _build_config,
    _deep_merge,
    _interpolate_env,
    _set_nested,
    load_config,
)
from sibyl.config.schema import SibylConfig

# ============================================================
# Environment variable interpolation
# ============================================================


class TestInterpolation:
    def test_simple_var(self, monkeypatch):
        monkeypatch.setenv("TEST_KEY", "secret123")
        assert _interpolate_env("${TEST_KEY}") == "secret123"

    def test_missing_var(self, monkeypatch):
        monkeypatch.delenv("NONEXISTENT_VAR", raising=False)
        assert _interpolate_env("${NONEXISTENT_VAR}") == ""

    def test_nested_dict(self, monkeypatch):
        monkeypatch.setenv("MY_KEY", "val")
        result = _interpolate_env({"a": {"b": "${MY_KEY}"}})
        assert result == {"a": {"b": "val"}}

    def test_list(self, monkeypatch):
        monkeypatch.setenv("X", "found")
        result = _interpolate_env(["${X}", "plain"])
        assert result == ["found", "plain"]

    def test_non_string_passthrough(self):
        assert _interpolate_env(42) == 42
        assert _interpolate_env(True) is True


# ============================================================
# Deep merge
# ============================================================


class TestDeepMerge:
    def test_flat_override(self):
        result = _deep_merge({"a": 1}, {"a": 2})
        assert result == {"a": 2}

    def test_nested_merge(self):
        base = {"a": {"x": 1, "y": 2}}
        override = {"a": {"y": 3, "z": 4}}
        result = _deep_merge(base, override)
        assert result == {"a": {"x": 1, "y": 3, "z": 4}}

    def test_new_keys_added(self):
        result = _deep_merge({"a": 1}, {"b": 2})
        assert result == {"a": 1, "b": 2}

    def test_non_dict_replaces_dict(self):
        result = _deep_merge({"a": {"nested": 1}}, {"a": "flat"})
        assert result == {"a": "flat"}


# ============================================================
# set_nested
# ============================================================


class TestSetNested:
    def test_simple_path(self):
        data = {}
        _set_nested(data, ("key",), "value")
        assert data == {"key": "value"}

    def test_deep_path(self):
        data = {}
        _set_nested(data, ("a", "b", "c"), "deep")
        assert data == {"a": {"b": {"c": "deep"}}}

    def test_bool_conversion(self):
        data = {}
        _set_nested(data, ("flag",), "true")
        assert data["flag"] is True

    def test_int_conversion(self):
        data = {}
        _set_nested(data, ("count",), "42")
        assert data["count"] == 42

    def test_float_conversion(self):
        data = {}
        _set_nested(data, ("rate",), "0.15")
        assert data["rate"] == 0.15


# ============================================================
# Build config from raw dict
# ============================================================


class TestBuildConfig:
    def test_empty_dict_returns_defaults(self):
        config = _build_config({})
        assert isinstance(config, SibylConfig)
        assert config.paper_mode is True
        assert config.risk.bankroll_cents == 100_000

    def test_risk_override(self):
        config = _build_config({"risk": {"bankroll_cents": 500_000}})
        assert config.risk.bankroll_cents == 500_000

    def test_strategy_config(self):
        config = _build_config({"strategy": {"directional": {"min_edge_cents": 10}}})
        assert config.strategies.directional.min_edge_cents == 10

    def test_domain_config(self):
        config = _build_config({"domains": {"nfl": {"enabled": True, "model_dir": "/models/nfl"}}})
        assert "nfl" in config.domains
        assert config.domains["nfl"].model_dir == "/models/nfl"

    def test_unknown_keys_ignored(self):
        """Unknown keys in TOML don't crash the loader."""
        config = _build_config({"risk": {"bankroll_cents": 100, "unknown_field": True}})
        assert config.risk.bankroll_cents == 100

    def test_tournament_block_parses(self):
        """[tournament] from a materialized variant TOML lands in cfg.tournament.

        Regression guard: pre-fix (2026-05-23) the loader silently dropped
        this section because no TournamentConfig dataclass existed, so the
        tournament rec publisher had no variant name to attach.
        """
        config = _build_config(
            {
                "tournament": {
                    "variant_name": "equities_baseline",
                    "domain": "equities",
                    "model_id": "equities_v7",
                }
            }
        )
        assert config.tournament.variant_name == "equities_baseline"
        assert config.tournament.domain == "equities"
        assert config.tournament.model_id == "equities_v7"

    def test_tournament_default_empty(self):
        """Without a [tournament] block, fields default to empty strings."""
        config = _build_config({})
        assert config.tournament.variant_name == ""
        assert config.tournament.domain == ""
        assert config.tournament.model_id == ""


# ============================================================
# Full load_config with TOML file
# ============================================================


class TestLoadConfig:
    def test_snapshot_reader_parses_exact_bytes_in_priority_order(self, tmp_path, monkeypatch):
        from sibyl.config import loader

        paths = [tmp_path / name for name in ("system", "user", "project", "book", "env")]
        monkeypatch.setattr(loader, "_SYSTEM_CONFIG", paths[0])
        monkeypatch.setattr(loader, "_USER_CONFIG", paths[1])
        monkeypatch.setattr(loader, "_PROJECT_CONFIG", paths[2])
        monkeypatch.setenv("SIBYL_CONFIG", str(paths[-1]))
        monkeypatch.setenv("RELOAD_TEST_MODEL", "snapshot-model")
        snapshots = {
            paths[0]: b"[risk]\nbankroll_cents = 234567\n",
            paths[1]: b"[trader]\npoll_interval_seconds = 11\n",
            paths[2]: None,
            paths[3]: b"[trader]\npoll_interval_seconds = 17\n",
            paths[4]: b'[trader]\npoll_interval_seconds = 23\nmodel_id = "${RELOAD_TEST_MODEL}"\n',
        }
        reads = []

        def read_source(path):
            reads.append(path)
            # On-disk content must never be reopened after reading the snapshot.
            path.write_text("invalid TOML !")
            return snapshots[path]

        config = load_config(paths[3], read_source=read_source)
        assert reads == paths
        assert config.risk.bankroll_cents == 234567
        assert config.trader.poll_interval_seconds == 23
        assert config.trader.model_id == "snapshot-model"

    def test_snapshot_reader_requires_explicit_source(self, tmp_path, monkeypatch):
        with pytest.raises(FileNotFoundError, match="Config file not found"):
            load_config(tmp_path / "absent", read_source=lambda path: None)

    def test_load_from_file(self, tmp_path):
        toml_content = b"""
paper_mode = false

[risk]
bankroll_cents = 200_000
max_daily_loss_pct = 0.05

[exchange.kalshi]
base_url = "https://demo-api.kalshi.co"
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        config = load_config(config_path)
        assert config.paper_mode is False
        assert config.risk.bankroll_cents == 200_000
        assert config.exchange_kalshi.base_url == "https://demo-api.kalshi.co"

    def test_load_missing_file_raises(self):
        with pytest.raises(FileNotFoundError, match="Config file not found"):
            load_config("/nonexistent/path.toml")

    def test_env_var_override(self, monkeypatch, tmp_path):
        monkeypatch.setenv("KALSHI_API_KEY", "test-key-123")
        toml_content = b"paper_mode = true\n"
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        config = load_config(config_path)
        assert config.exchange_kalshi.api_key == "test-key-123"

    def test_env_interpolation_in_toml(self, monkeypatch, tmp_path):
        monkeypatch.setenv("MY_SECRET", "s3cr3t")
        toml_content = b"""
[exchange.kalshi]
api_key = "${MY_SECRET}"
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        config = load_config(config_path)
        assert config.exchange_kalshi.api_key == "s3cr3t"

    def test_loader_warns_on_unknown_keys(self, tmp_path, caplog):
        """Loader should warn when TOML keys don't match schema fields."""
        import logging

        toml_content = b"""
[strategy.directional]
min_edge_cents = 5
totally_bogus_key = 42
another_fake = "oops"
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        with caplog.at_level(logging.WARNING):
            config = load_config(config_path)
        assert config.strategies.directional.min_edge_cents == 5
        assert "totally_bogus_key" in caplog.text
        assert "another_fake" in caplog.text

    def test_no_warning_for_valid_keys(self, tmp_path, caplog):
        """No warnings should appear when all TOML keys are valid."""
        import logging

        toml_content = b"""
[strategy.directional]
min_edge_cents = 8
use_wasserstein_kelly = true
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        with caplog.at_level(logging.WARNING):
            load_config(config_path)
        # No "unknown keys" warnings
        assert "unknown keys" not in caplog.text.lower()

    def test_all_strategy_configs_parsed(self, tmp_path):
        """All 9 strategy config types should be parsed from TOML."""
        toml_content = b"""
[strategy.contextual_bandit]
enabled = true
alpha = 2.0

[strategy.mean_reversion]
enabled = true
entry_z_threshold = 1.5

[strategy.cross_exchange_arb]
enabled = true
min_edge_cents = 8

[strategy.ensemble]
enabled = true
min_agreement = 0.7

[strategy.portfolio]
enabled = true
risk_aversion = 3.0
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        config = load_config(config_path)
        assert config.strategies.contextual_bandit.enabled is True
        assert config.strategies.contextual_bandit.alpha == 2.0
        assert config.strategies.mean_reversion.enabled is True
        assert config.strategies.mean_reversion.entry_z_threshold == 1.5
        assert config.strategies.cross_exchange_arb.enabled is True
        assert config.strategies.cross_exchange_arb.min_edge_cents == 8
        assert config.strategies.ensemble.enabled is True
        assert config.strategies.ensemble.min_agreement == 0.7
        assert config.strategies.portfolio.enabled is True
        assert config.strategies.portfolio.risk_aversion == 3.0
