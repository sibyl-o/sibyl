"""Tests for strict config validation, new exchange configs, and CLI validate command."""

from __future__ import annotations

import dataclasses

import pytest

from sibyl.config.loader import (
    _build_config,
    _build_dataclass,
    config_sources,
    load_config,
)
from sibyl.config.schema import (
    AlpacaExchangeConfig,
    IBKRExchangeConfig,
    KrakenExchangeConfig,
    RiskConfig,
    SibylConfig,
)

# ============================================================
# Strict mode in _build_dataclass
# ============================================================


class TestBuildDataclassStrict:
    def test_strict_raises_on_unknown_keys(self):
        """strict=True should raise ValueError listing unknown and valid keys."""
        with pytest.raises(ValueError, match="unknown keys.*bogus_key"):
            _build_dataclass(
                RiskConfig,
                {"bankroll_cents": 100, "bogus_key": True},
                strict=True,
            )

    def test_strict_error_lists_valid_fields(self):
        """The ValueError message should include valid field names."""
        with pytest.raises(ValueError, match="Valid fields:.*bankroll_cents"):
            _build_dataclass(
                RiskConfig,
                {"not_real": 1},
                strict=True,
            )

    def test_strict_passes_with_valid_keys(self):
        """No error when all keys are valid."""
        result = _build_dataclass(
            RiskConfig,
            {"bankroll_cents": 500_000},
            strict=True,
        )
        assert result.bankroll_cents == 500_000

    def test_strict_passes_empty_dict(self):
        """No error with empty dict (all defaults)."""
        result = _build_dataclass(RiskConfig, {}, strict=True)
        assert result.bankroll_cents == 100_000

    def test_non_strict_warns_on_unknown_keys(self, caplog):
        """Default (non-strict) should warn but not raise."""
        import logging

        with caplog.at_level(logging.WARNING):
            result = _build_dataclass(
                RiskConfig,
                {"bankroll_cents": 100, "fake_field": "oops"},
                strict=False,
            )
        assert result.bankroll_cents == 100
        assert "fake_field" in caplog.text

    def test_strict_multiple_unknown_keys(self):
        """All unknown keys should be listed in the error."""
        with pytest.raises(ValueError, match="alpha_unknown") as exc_info:
            _build_dataclass(
                RiskConfig,
                {"alpha_unknown": 1, "zeta_bogus": 2},
                strict=True,
            )
        assert "zeta_bogus" in str(exc_info.value)


# ============================================================
# Strict mode in load_config
# ============================================================


class TestLoadConfigStrict:
    def test_strict_load_raises_on_unknown(self, tmp_path):
        toml_content = b"""
[strategy.directional]
min_edge_cents = 5
totally_bogus_key = 42
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        with pytest.raises(ValueError, match="totally_bogus_key"):
            load_config(config_path, strict=True)

    def test_strict_load_passes_valid(self, tmp_path):
        toml_content = b"""
paper_mode = false

[risk]
bankroll_cents = 200_000
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        cfg = load_config(config_path, strict=True)
        assert cfg.paper_mode is False
        assert cfg.risk.bankroll_cents == 200_000

    def test_non_strict_is_default(self, tmp_path, caplog):
        """Default load_config() should not raise on unknown keys."""
        import logging

        toml_content = b"""
[risk]
bankroll_cents = 100
unknown_field = true
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        with caplog.at_level(logging.WARNING):
            cfg = load_config(config_path)
        assert cfg.risk.bankroll_cents == 100
        assert "unknown_field" in caplog.text


# ============================================================
# Strict mode in _build_config
# ============================================================


class TestBuildConfigStrict:
    def test_strict_propagates_to_nested(self):
        raw = {"risk": {"bankroll_cents": 100, "bad_key": True}}
        with pytest.raises(ValueError, match="bad_key"):
            _build_config(raw, strict=True)

    def test_strict_propagates_to_strategy(self):
        raw = {"strategy": {"directional": {"typo_field": 1}}}
        with pytest.raises(ValueError, match="typo_field"):
            _build_config(raw, strict=True)

    def test_strict_propagates_to_exchange(self):
        raw = {"exchange": {"kalshi": {"wrong_key": "x"}}}
        with pytest.raises(ValueError, match="wrong_key"):
            _build_config(raw, strict=True)

    def test_strict_ok_with_empty(self):
        cfg = _build_config({}, strict=True)
        assert isinstance(cfg, SibylConfig)


# ============================================================
# New exchange configs — schema
# ============================================================


class TestNewExchangeSchemas:
    def test_kraken_defaults(self):
        cfg = KrakenExchangeConfig()
        assert cfg.api_key == ""
        assert cfg.api_secret == ""
        assert cfg.base_url == "https://api.kraken.com"

    def test_ibkr_defaults(self):
        cfg = IBKRExchangeConfig()
        assert cfg.host == "localhost"
        assert cfg.port == 4002
        assert cfg.client_id == 1
        assert cfg.paper is True

    def test_alpaca_defaults(self):
        cfg = AlpacaExchangeConfig()
        assert cfg.api_key == ""
        assert cfg.api_secret == ""
        assert cfg.base_url == "https://paper-api.alpaca.markets"
        assert cfg.feed == "iex"

    def test_kraken_fields(self):
        fields = {f.name for f in dataclasses.fields(KrakenExchangeConfig)}
        assert fields == {"api_key", "api_secret", "base_url"}

    def test_ibkr_fields(self):
        fields = {f.name for f in dataclasses.fields(IBKRExchangeConfig)}
        assert fields == {"host", "port", "client_id", "paper"}

    def test_alpaca_fields(self):
        fields = {f.name for f in dataclasses.fields(AlpacaExchangeConfig)}
        assert fields == {"api_key", "api_secret", "base_url", "feed"}


# ============================================================
# New exchange configs — SibylConfig integration
# ============================================================


class TestNewExchangeInSibylConfig:
    def test_sibyl_config_has_new_exchanges(self):
        fields = {f.name for f in dataclasses.fields(SibylConfig)}
        assert "exchange_kraken" in fields
        assert "exchange_ibkr" in fields
        assert "exchange_alpaca" in fields

    def test_defaults_populated(self):
        cfg = SibylConfig()
        assert isinstance(cfg.exchange_kraken, KrakenExchangeConfig)
        assert isinstance(cfg.exchange_ibkr, IBKRExchangeConfig)
        assert isinstance(cfg.exchange_alpaca, AlpacaExchangeConfig)


# ============================================================
# New exchange configs — loader wiring
# ============================================================


class TestNewExchangeLoaderWiring:
    def test_kraken_from_toml(self, tmp_path):
        toml_content = b"""
[exchange.kraken]
api_key = "krak-key"
api_secret = "krak-secret"
base_url = "https://api.kraken.com/0"
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        cfg = load_config(config_path)
        assert cfg.exchange_kraken.api_key == "krak-key"
        assert cfg.exchange_kraken.api_secret == "krak-secret"
        assert cfg.exchange_kraken.base_url == "https://api.kraken.com/0"

    def test_ibkr_from_toml(self, tmp_path):
        toml_content = b"""
[exchange.ibkr]
host = "192.168.1.10"
port = 4001
client_id = 5
paper = false
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        cfg = load_config(config_path)
        assert cfg.exchange_ibkr.host == "192.168.1.10"
        assert cfg.exchange_ibkr.port == 4001
        assert cfg.exchange_ibkr.client_id == 5
        assert cfg.exchange_ibkr.paper is False

    def test_alpaca_from_toml(self, tmp_path, monkeypatch):
        # Clear env vars so TOML values aren't overridden
        monkeypatch.delenv("ALPACA_API_KEY", raising=False)
        monkeypatch.delenv("ALPACA_API_SECRET", raising=False)
        toml_content = b"""
[exchange.alpaca]
api_key = "ALP-KEY"
api_secret = "ALP-SECRET"
base_url = "https://api.alpaca.markets"
feed = "sip"
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        cfg = load_config(config_path)
        assert cfg.exchange_alpaca.api_key == "ALP-KEY"
        assert cfg.exchange_alpaca.api_secret == "ALP-SECRET"
        assert cfg.exchange_alpaca.base_url == "https://api.alpaca.markets"
        assert cfg.exchange_alpaca.feed == "sip"

    def test_all_exchanges_from_toml(self, tmp_path, monkeypatch):
        # Clear all exchange env vars so TOML values aren't overridden
        for var in (
            "KALSHI_API_KEY",
            "KALSHI_USER_ID",
            "KALSHI_PRIVATE_KEY_PATH",
            "POLYMARKET_API_KEY",
            "POLYMARKET_API_SECRET",
            "POLYMARKET_PASSPHRASE",
            "POLYMARKET_ADDRESS",
            "KRAKEN_API_KEY",
            "KRAKEN_API_SECRET",
            "IBKR_HOST",
            "IBKR_PORT",
            "IBKR_CLIENT_ID",
            "IBKR_PAPER",
            "ALPACA_API_KEY",
            "ALPACA_API_SECRET",
            "PUBLIC_API_SECRET",
            "PUBLIC_ACCOUNT_ID",
        ):
            monkeypatch.delenv(var, raising=False)
        toml_content = b"""
[exchange.kalshi]
api_key = "kalshi-key"

[exchange.polymarket]
api_key = "poly-key"

[exchange.kraken]
api_key = "krak-key"

[exchange.ibkr]
port = 4001

[exchange.alpaca]
api_key = "alp-key"
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        cfg = load_config(config_path)
        assert cfg.exchange_kalshi.api_key == "kalshi-key"
        assert cfg.exchange_polymarket.api_key == "poly-key"
        assert cfg.exchange_kraken.api_key == "krak-key"
        assert cfg.exchange_ibkr.port == 4001
        assert cfg.exchange_alpaca.api_key == "alp-key"


# ============================================================
# New exchange configs — env var overrides
# ============================================================


class TestNewExchangeEnvOverrides:
    def test_kraken_env_overrides(self, monkeypatch, tmp_path):
        monkeypatch.setenv("KRAKEN_API_KEY", "env-krak-key")
        monkeypatch.setenv("KRAKEN_API_SECRET", "env-krak-secret")
        toml_content = b"paper_mode = true\n"
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        cfg = load_config(config_path)
        assert cfg.exchange_kraken.api_key == "env-krak-key"
        assert cfg.exchange_kraken.api_secret == "env-krak-secret"

    def test_ibkr_env_overrides(self, monkeypatch, tmp_path):
        monkeypatch.setenv("IBKR_HOST", "10.0.0.1")
        monkeypatch.setenv("IBKR_PORT", "4001")
        monkeypatch.setenv("IBKR_CLIENT_ID", "3")
        monkeypatch.setenv("IBKR_PAPER", "false")
        toml_content = b"paper_mode = true\n"
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        cfg = load_config(config_path)
        assert cfg.exchange_ibkr.host == "10.0.0.1"
        assert cfg.exchange_ibkr.port == 4001
        assert cfg.exchange_ibkr.client_id == 3
        assert cfg.exchange_ibkr.paper is False

    def test_alpaca_env_overrides(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ALPACA_API_KEY", "env-alp-key")
        monkeypatch.setenv("ALPACA_API_SECRET", "env-alp-secret")
        toml_content = b"paper_mode = true\n"
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        cfg = load_config(config_path)
        assert cfg.exchange_alpaca.api_key == "env-alp-key"
        assert cfg.exchange_alpaca.api_secret == "env-alp-secret"


# ============================================================
# Strict mode with new exchanges
# ============================================================


class TestNewExchangeStrict:
    def test_strict_kraken_unknown_key(self, tmp_path):
        toml_content = b"""
[exchange.kraken]
api_key = "key"
bad_field = "oops"
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        with pytest.raises(ValueError, match="bad_field"):
            load_config(config_path, strict=True)

    def test_strict_ibkr_unknown_key(self, tmp_path):
        toml_content = b"""
[exchange.ibkr]
host = "localhost"
unknown_ibkr = 42
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        with pytest.raises(ValueError, match="unknown_ibkr"):
            load_config(config_path, strict=True)

    def test_strict_alpaca_unknown_key(self, tmp_path):
        toml_content = b"""
[exchange.alpaca]
api_key = "key"
fake_alpaca = true
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)
        with pytest.raises(ValueError, match="fake_alpaca"):
            load_config(config_path, strict=True)


# ============================================================
# config_sources helper
# ============================================================


class TestConfigSources:
    def test_returns_three_base_sources(self, monkeypatch):
        monkeypatch.delenv("SIBYL_CONFIG", raising=False)
        sources = config_sources()
        assert len(sources) == 3
        labels = [s[0] for s in sources]
        assert labels == ["system", "user", "project"]

    def test_includes_env_source(self, monkeypatch, tmp_path):
        env_path = tmp_path / "env-config.toml"
        env_path.write_bytes(b"paper_mode = true\n")
        monkeypatch.setenv("SIBYL_CONFIG", str(env_path))
        sources = config_sources()
        assert len(sources) == 4
        assert sources[3][0] == "env (SIBYL_CONFIG)"
        assert sources[3][2] is True  # exists

    def test_env_source_missing_file(self, monkeypatch):
        monkeypatch.setenv("SIBYL_CONFIG", "/nonexistent/path.toml")
        sources = config_sources()
        assert len(sources) == 4
        assert sources[3][2] is False  # does not exist


# ============================================================
# CLI validate command
# ============================================================


class TestConfigValidateCLI:
    """Test the `sibyl config validate` CLI command via CliRunner."""

    def test_validate_default_no_crash(self):
        """validate with no config file should succeed (all defaults)."""
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["config", "validate"])
        assert result.exit_code == 0
        assert "Config Sources" in result.output
        assert "Risk Thresholds" in result.output

    def test_validate_with_valid_config(self, tmp_path):
        """validate should report valid for a correct config."""
        from typer.testing import CliRunner

        from sibyl.cli import app

        toml_content = b"""
paper_mode = true

[risk]
bankroll_cents = 100_000
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)

        runner = CliRunner()
        result = runner.invoke(app, ["config", "validate", "-c", str(config_path)])
        assert result.exit_code == 0

    def test_validate_strict_rejects_unknown(self, tmp_path):
        """validate --strict should exit 1 on unknown keys."""
        from typer.testing import CliRunner

        from sibyl.cli import app

        toml_content = b"""
[risk]
bankroll_cents = 100
totally_fake_key = true
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)

        runner = CliRunner()
        result = runner.invoke(app, ["config", "validate", "-c", str(config_path), "--strict"])
        assert result.exit_code == 1
        assert "totally_fake_key" in result.output

    def test_validate_shows_exchange_warnings(self):
        """validate should warn about empty exchange credentials."""
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["config", "validate"])
        assert result.exit_code == 0
        # Default config has no credentials — should see "not configured"
        assert "not configured" in result.output

    def test_validate_shows_domain_model_dir(self, tmp_path):
        """validate should check domain model_dir existence."""
        from typer.testing import CliRunner

        from sibyl.cli import app

        toml_content = b"""
[domains.nfl]
enabled = true
model_dir = "/nonexistent/model/path"
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)

        runner = CliRunner()
        result = runner.invoke(app, ["config", "validate", "-c", str(config_path)])
        assert result.exit_code == 0
        assert "missing" in result.output or "warning" in result.output.lower()

    def test_config_show_still_works(self, tmp_path):
        """The old 'sibyl config' show command should still work as 'sibyl config show'."""
        from typer.testing import CliRunner

        from sibyl.cli import app

        toml_content = b"""
paper_mode = false

[risk]
bankroll_cents = 200_000
"""
        config_path = tmp_path / "test.toml"
        config_path.write_bytes(toml_content)

        runner = CliRunner()
        result = runner.invoke(app, ["config", "show", "-c", str(config_path)])
        assert result.exit_code == 0
        assert "200000" in result.output or "200_000" in result.output
