"""Integration tests for config loading → component wiring.

Tests that TOML config files correctly assemble a fully wired trading system
via load_config() → create_live_trader(). No external exchange connections
needed — all tests use paper mode.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from sibyl.config.loader import load_config
from sibyl.config.schema import SibylConfig
from sibyl.execution.live_trader import LiveTrader

pytestmark = pytest.mark.integration

CONFIG_DIR = Path(__file__).resolve().parents[2] / "configs"


class TestPaperCryptoConfig:
    """Load paper_crypto_v12.toml → create_live_trader() → verify wiring."""

    @pytest.fixture()
    def paper_config(self) -> SibylConfig:
        # paper_crypto_v12.toml was retired to configs/.archive/; it remains the
        # source of truth for this crypto config-wiring guard.
        config_path = CONFIG_DIR / ".archive" / "paper_crypto_v12.toml"
        if not config_path.exists():
            pytest.skip(f"Config file not found: {config_path}")
        return load_config(config_path)

    def test_paper_crypto_config_loads(self, paper_config: SibylConfig) -> None:
        """Verify TOML values are parsed into the typed config correctly."""
        assert paper_config.paper_mode is True
        assert paper_config.risk.bankroll_cents == 1_000_000
        assert paper_config.risk.max_daily_loss_pct == 0.10
        assert paper_config.risk.enforce_vpin_gate is False
        assert paper_config.risk.enforce_kill_switch is True

        # Strategy values
        assert paper_config.strategies.directional.min_edge_cents == 8
        assert paper_config.strategies.directional.kelly_fraction_cap == 0.15
        assert paper_config.strategies.directional.use_wasserstein_kelly is True

        # Mean reversion
        assert paper_config.strategies.mean_reversion.enabled is True
        assert paper_config.strategies.mean_reversion.entry_z_threshold == 2.0

        # Domain config
        crypto_domain = paper_config.domains.get("crypto")
        assert crypto_domain is not None
        assert crypto_domain.enabled is True
        assert crypto_domain.model_dir == "models/crypto_v12"

        # Trader config
        assert paper_config.trader.mode == "paper"
        assert paper_config.trader.poll_interval_seconds == 30.0

    def test_paper_crypto_creates_trader(
        self,
        paper_config: SibylConfig,
        close_factory_scoreboard_workers: None,  # (#1830) drains the scoreboard-worker
    ) -> None:
        """Full wiring: config → create_live_trader() → LiveTrader object.

        ``create_live_trader`` wires a ``ScoreboardSubscriber(defer=True)``
        whose worker thread the returned trader gives no handle to close —
        the shared fixture (tests/conftest.py) is requested EXPLICITLY here
        (not via an integration-wide autouse shim, which would defeat the
        leak guard's forcing function).
        """
        from sibyl.cli.factory import create_live_trader

        # Patch CryptoDataFetcher at its definition module (it's imported
        # inside create_live_trader via lazy import)
        with patch(
            "sibyl.domains.crypto.data.fetcher.CryptoDataFetcher",
            autospec=True,
        ):
            trader = create_live_trader(
                paper_config,
                strategy="directional",
                domain="crypto",
                exchange="kalshi",
                paper=True,
            )

        assert isinstance(trader, LiveTrader)
        assert trader._config.mode == "paper"


class TestRiskConfigPassthrough:
    """TOML risk settings correctly reach the RiskManager."""

    def test_risk_config_values_reach_risk_manager(self) -> None:
        """Build a RiskManager from config values and verify passthrough."""
        from sibyl.risk.kill_switch import KillSwitchConfig
        from sibyl.risk.position_limits import LimitConfig
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        # Simulate what create_live_trader does with paper_crypto_v12 values
        risk_config = RiskManagerConfig(
            limit_config=LimitConfig(
                max_exposure_pct=0.50,
                max_position_pct=0.10,
            ),
            kill_switch_config=KillSwitchConfig(
                max_daily_loss_pct=0.10,
                max_drawdown_pct=0.10,
                max_consecutive_errors=10,
            ),
            enforce_feature_health=False,
            enforce_kill_switch=True,
            enforce_position_limits=True,
            enforce_vpin_gate=False,
        )
        rm = RiskManager(bankroll_cents=1_000_000, config=risk_config)

        assert rm.config.enforce_vpin_gate is False
        assert rm.config.enforce_kill_switch is True
        assert rm.config.enforce_feature_health is False
        assert rm._kill_switch.config.max_daily_loss_pct == 0.10
        assert rm._kill_switch.config.max_drawdown_pct == 0.10

    def test_vpin_gate_disabled_allows_signal(self) -> None:
        """When enforce_vpin_gate=False, VPIN layer is skipped entirely."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        from .conftest import make_signal

        rm = RiskManager(
            bankroll_cents=1_000_000,
            config=RiskManagerConfig(
                enforce_vpin_gate=False,
                enforce_feature_health=False,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
            ),
        )
        signal = make_signal()
        result = rm.check_signal(signal)
        assert result.approved, f"Signal should be approved with gates disabled: {result.reason}"


class TestUnknownConfigKey:
    """TOML with typo key → no crash, correct keys still wired."""

    def test_unknown_risk_key_ignored(self, tmp_path: Path) -> None:
        """A typo key like 'bankrol_cents' doesn't crash config loading."""
        toml_content = """\
paper_mode = true

[risk]
bankroll_cents = 50_000
bankrol_cents = 999_999
max_daily_loss_pct = 0.05
enforce_kill_switch = true

[trader]
mode = "paper"

[strategy.directional]
enabled = true
min_edge_cents = 5
"""
        config_file = tmp_path / "test_config.toml"
        config_file.write_text(toml_content)

        config = load_config(config_file)

        # Correct key is used; typo key ignored silently (with warning log)
        assert config.risk.bankroll_cents == 50_000
        assert config.risk.max_daily_loss_pct == 0.05
        assert config.risk.enforce_kill_switch is True

    def test_unknown_strategy_key_ignored(self, tmp_path: Path) -> None:
        """Unknown keys in strategy section don't crash."""
        toml_content = """\
paper_mode = true

[strategy.directional]
enabled = true
min_edge_cents = 5
nonexistent_param = 42
"""
        config_file = tmp_path / "test_config.toml"
        config_file.write_text(toml_content)

        config = load_config(config_file)
        assert config.strategies.directional.min_edge_cents == 5
        assert config.strategies.directional.enabled is True
