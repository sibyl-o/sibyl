"""Tests for CLI run command validation: config errors, option validation, flag conflicts."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from sibyl.cli import (
    VALID_DOMAINS,
    VALID_EXCHANGES,
    VALID_STRATEGIES,
    _validate_option,
    app,
)

runner = CliRunner()


class TestConfigLoadErrorHandling:
    """Fix 1: Config load failure shows friendly error instead of raw traceback."""

    def test_invalid_config_path_exits_with_error(self):
        """Non-existent config file shows friendly error and exits 1."""
        result = runner.invoke(app, ["run", "--config", "/tmp/nonexistent_sibyl.toml"])
        assert result.exit_code == 1
        assert "Failed to load config" in result.output
        assert "/tmp/nonexistent_sibyl.toml" in result.output

    def test_malformed_config_exits_with_error(self, tmp_path):
        """Malformed TOML shows friendly error with file path."""
        bad_config = tmp_path / "bad.toml"
        bad_config.write_text("this is not valid toml [[[")
        result = runner.invoke(app, ["run", "--config", str(bad_config)])
        assert result.exit_code == 1
        assert "Failed to load config" in result.output
        # Path may be line-wrapped by Rich console, so check basename
        assert bad_config.name in result.output.replace("\n", "")

    def test_valid_config_no_error_message(self, tmp_path):
        """A valid TOML config proceeds past the config load step.

        We use an invalid domain to short-circuit before trader creation,
        confirming the config error message does NOT appear.
        """
        good_config = tmp_path / "good.toml"
        good_config.write_text("[trader]\nmode = 'paper'\n")
        result = runner.invoke(app, ["run", "--config", str(good_config), "--domain", "bogus"])
        assert "Failed to load config" not in result.output
        # It should proceed to domain validation and fail there
        assert "Invalid domain" in result.output


class TestValidateOptionHelper:
    """Unit tests for the _validate_option helper function."""

    def test_valid_value_does_not_raise(self):
        """Valid value passes silently."""
        _validate_option("nfl", VALID_DOMAINS, "domain")

    def test_empty_value_does_not_raise(self):
        """Empty string (default domain) passes — validated after resolution."""
        _validate_option("", VALID_DOMAINS, "domain")

    def test_invalid_value_raises_exit(self):
        """Invalid value raises typer.Exit.

        Catch ``typer.Exit`` (what ``_validate_option`` raises and prod code catches),
        not ``click.exceptions.Exit`` — typer >=0.26 vendors click internally as
        ``typer._click`` so ``typer.Exit`` is no longer the top-level ``click.Exit``.
        ``typer.Exit`` is the version-stable identity across both.
        """
        import typer

        with pytest.raises(typer.Exit) as exc_info:
            _validate_option("politics", VALID_DOMAINS, "domain")
        assert exc_info.value.exit_code == 1


class TestDomainValidation:
    """Fix 2: Invalid domain values are caught early."""

    @pytest.mark.parametrize("domain", list(VALID_DOMAINS))
    def test_all_valid_domains_accepted(self, domain):
        """Every known domain passes validation."""
        _validate_option(domain, VALID_DOMAINS, "domain")

    def test_invalid_domain_exits(self):
        """Unknown domain shows valid options and exits 1."""
        result = runner.invoke(app, ["run", "--domain", "politics"])
        assert result.exit_code == 1
        assert "Invalid domain" in result.output
        assert "politics" in result.output
        # Should list valid options
        assert "nfl" in result.output
        assert "crypto" in result.output

    def test_typo_domain_exits(self):
        """Typo in domain name exits with helpful error."""
        result = runner.invoke(app, ["run", "--domain", "cryto"])
        assert result.exit_code == 1
        assert "Invalid domain" in result.output

    @pytest.mark.parametrize("value", ["nfl,weather", " nfl , weather "])
    def test_domain_list_reaches_factory(self, monkeypatch, value):
        from unittest.mock import Mock

        factory = Mock(side_effect=RuntimeError("factory reached"))
        monkeypatch.setattr("sibyl.cli.factory.create_live_trader", factory)
        result = runner.invoke(app, ["run", "--domain", value, "--paper"])
        assert "factory reached" in result.output
        assert factory.call_args.kwargs["domain"] == "nfl,weather"

    @pytest.mark.parametrize("value", ["nfl,bogus", "nfl,", ",weather", "nfl,,weather"])
    def test_invalid_domain_list_never_reaches_factory(self, monkeypatch, value):
        from unittest.mock import Mock

        factory = Mock()
        monkeypatch.setattr("sibyl.cli.factory.create_live_trader", factory)
        result = runner.invoke(app, ["run", "--domain", value, "--paper"])
        assert result.exit_code == 1
        assert "Invalid domain" in result.output
        factory.assert_not_called()


class TestExchangeValidation:
    """Fix 2: Invalid exchange values are caught early."""

    @pytest.mark.parametrize("exchange", list(VALID_EXCHANGES))
    def test_all_valid_exchanges_accepted(self, exchange):
        """Every known exchange passes validation."""
        _validate_option(exchange, VALID_EXCHANGES, "exchange")

    def test_invalid_exchange_exits(self):
        """Unknown exchange shows valid options and exits 1."""
        result = runner.invoke(app, ["run", "--exchange", "binance"])
        assert result.exit_code == 1
        assert "Invalid exchange" in result.output
        assert "binance" in result.output
        assert "kalshi" in result.output

    def test_paper_exchange_accepted(self):
        """'paper' is a valid exchange value."""
        _validate_option("paper", VALID_EXCHANGES, "exchange")


class TestStrategyValidation:
    """Fix 2: Invalid strategy values are caught early."""

    @pytest.mark.parametrize("strategy", list(VALID_STRATEGIES))
    def test_all_valid_strategies_accepted(self, strategy):
        """Every known strategy passes validation."""
        _validate_option(strategy, VALID_STRATEGIES, "strategy")

    def test_invalid_strategy_exits(self):
        """Unknown strategy shows valid options and exits 1."""
        result = runner.invoke(app, ["run", "--strategy", "momentum"])
        assert result.exit_code == 1
        assert "Invalid strategy" in result.output
        assert "momentum" in result.output
        assert "directional" in result.output


class TestIncompatibleFlagDetection:
    """Fix 3: --streaming and --ppo-tuner cannot be used together."""

    def test_streaming_and_ppo_tuner_conflict(self):
        """Both flags together shows conflict error and exits 1."""
        result = runner.invoke(app, ["run", "--streaming", "--ppo-tuner"])
        assert result.exit_code == 1
        assert "--streaming" in result.output
        assert "--ppo-tuner" in result.output
        assert "cannot be used together" in result.output

    def test_streaming_alone_ok(self):
        """--streaming alone does not trigger conflict."""
        # Use an invalid domain to short-circuit before trader creation
        result = runner.invoke(app, ["run", "--streaming", "--domain", "bogus"])
        # Should NOT contain the conflict message (exits on domain validation instead)
        assert "cannot be used together" not in result.output
        assert "Invalid domain" in result.output

    def test_ppo_tuner_alone_ok(self):
        """--ppo-tuner alone does not trigger conflict."""
        # Use an invalid domain to short-circuit before trader creation
        result = runner.invoke(app, ["run", "--ppo-tuner", "--domain", "bogus"])
        assert "cannot be used together" not in result.output
        assert "Invalid domain" in result.output


class TestValidConstants:
    """Verify the valid option constants contain expected values."""

    def test_domains_include_all_eight(self):
        # 7 prediction-market + 1 futures (ADR-003 Phase 1). The
        # original test pinned 7 and broke when "futures" was added.
        assert len(VALID_DOMAINS) == 8
        for d in (
            "nfl",
            "crypto",
            "economics",
            "mlb",
            "nhl",
            "weather",
            "equities",
            "futures",
        ):
            assert d in VALID_DOMAINS

    def test_exchanges_include_all_seven(self):
        assert len(VALID_EXCHANGES) == 7
        for e in ("kalshi", "polymarket", "alpaca", "kraken", "ibkr", "public", "paper"):
            assert e in VALID_EXCHANGES

    def test_strategies_include_all_seventeen(self):
        # 10 prediction-market + 1 TSMOM futures (ADR-003 Phase 1) +
        # 6 weather (ensemble + 5 components). The original pin of 10 broke
        # when "futures" was added; it broke again when the weather strategies
        # landed. Membership matters more than the exact count.
        assert len(VALID_STRATEGIES) == 17
        for s in (
            "directional",
            "market_maker",
            "hybrid",
            "arbitrage",
            "stat_arb",
            "cross_exchange_arb",
            "longshot_fader",
            "mean_reversion",
            "microarb",
            "vrp_harvest",
            "futures",
            "weather_ensemble",
            "cycle_sniper",
            "hrrr_override",
            "tail_harvester",
            "pair_trader",
            "precip_timing",
        ):
            assert s in VALID_STRATEGIES
