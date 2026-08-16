"""Integration tests for execution module wiring.

Verifies that all 7 execution modules (DXBridge + 6 execution alpha) are
correctly instantiated from TOML config and attached to LiveTrader when
enabled.  Uses paper mode — no exchange connections required.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from sibyl.config.loader import load_config
from sibyl.config.schema import SibylConfig
from sibyl.execution.live_trader import LiveTrader

pytestmark = pytest.mark.integration


@pytest.fixture()
def execution_config(tmp_path: Path) -> SibylConfig:
    """Create a TOML config with all execution modules enabled."""
    toml_content = """\
paper_mode = true

[trader]
mode = "paper"
poll_interval_seconds = 30.0

[risk]
bankroll_cents = 100_000
enforce_kill_switch = true
enforce_vpin_gate = false
enforce_feature_health = false
enforce_liquidity = false
enforce_cvar_gate = false
enforce_drift_gate = false

[strategy.directional]
enabled = true
min_edge_cents = 5
use_logit_diffusion = true
logit_jump_scale = 0.3

[domains.crypto]
enabled = true

[dx_bridge]
enabled = true
base_dir = "/tmp/sibyl-dx-test/"
heartbeat_interval_s = 10.0
signal_instruments = ["BTC-PERPETUAL", "ETH-PERPETUAL"]

[execution_quality]
enabled = true
min_trades = 25
edge_capture_threshold = 0.25

[hawkes]
enabled = true
mu = 1.5
alpha = 0.4
beta = 1.2

[execution_timing]
enabled = true
max_deferral_hours = 4
liquidity_threshold = 0.4

[maker_taker]
enabled = true
fee_cents = 1.5
expected_queue_hours = 0.3

[execution_ml]
enabled = true
model_path = ""
"""
    config_file = tmp_path / "test_execution_modules.toml"
    config_file.write_text(toml_content)
    return load_config(config_file)


class TestExecutionModulesConfig:
    """Verify TOML values are parsed into typed config correctly."""

    def test_all_execution_configs_parsed(self, execution_config: SibylConfig) -> None:
        """All execution module configs are present and have correct values."""
        cfg = execution_config

        # DXBridge
        assert cfg.dx_bridge.enabled is True
        assert cfg.dx_bridge.base_dir == "/tmp/sibyl-dx-test/"
        assert cfg.dx_bridge.heartbeat_interval_s == 10.0
        assert cfg.dx_bridge.signal_instruments == [
            "BTC-PERPETUAL",
            "ETH-PERPETUAL",
        ]

        # ExecutionQuality
        assert cfg.execution_quality.enabled is True
        assert cfg.execution_quality.min_trades == 25
        assert cfg.execution_quality.edge_capture_threshold == 0.25

        # Hawkes
        assert cfg.hawkes.enabled is True
        assert cfg.hawkes.mu == 1.5
        assert cfg.hawkes.alpha == 0.4
        assert cfg.hawkes.beta == 1.2

        # ExecutionTiming
        assert cfg.execution_timing.enabled is True
        assert cfg.execution_timing.max_deferral_hours == 4
        assert cfg.execution_timing.liquidity_threshold == 0.4

        # MakerTaker
        assert cfg.maker_taker.enabled is True
        assert cfg.maker_taker.fee_cents == 1.5
        assert cfg.maker_taker.expected_queue_hours == 0.3

        # ExecutionML
        assert cfg.execution_ml.enabled is True
        assert cfg.execution_ml.model_path == ""

        # Directional logit diffusion
        assert cfg.strategies.directional.use_logit_diffusion is True
        assert cfg.strategies.directional.logit_jump_scale == 0.3

    def test_disabled_by_default(self) -> None:
        """A bare SibylConfig has all execution modules disabled."""
        cfg = SibylConfig()
        assert cfg.dx_bridge.enabled is False
        assert cfg.execution_quality.enabled is False
        assert cfg.hawkes.enabled is False
        assert cfg.execution_timing.enabled is False
        assert cfg.maker_taker.enabled is False
        assert cfg.execution_ml.enabled is False
        assert cfg.strategies.directional.use_logit_diffusion is False


class TestExecutionModulesWiring:
    """Verify factory wires all execution modules into LiveTrader."""

    def test_all_modules_attached_to_trader(
        self,
        execution_config: SibylConfig,
        close_factory_scoreboard_workers: None,  # (#1830) drains the scoreboard-worker
    ) -> None:
        """create_live_trader attaches all enabled execution modules.

        The three ``create_live_trader`` tests in this class request the
        shared close fixture (tests/conftest.py) EXPLICITLY — not via an
        integration-wide autouse shim, which would defeat the leak guard's
        forcing function — so the ``ScoreboardSubscriber(defer=True)`` worker
        the trader gives no handle to is close()d at teardown.
        """
        from sibyl.cli.factory import create_live_trader

        with patch(
            "sibyl.domains.crypto.data.fetcher.CryptoDataFetcher",
            autospec=True,
        ):
            trader = create_live_trader(
                execution_config,
                strategy="directional",
                domain="crypto",
                exchange="kalshi",
                paper=True,
            )

        assert isinstance(trader, LiveTrader)

        # DXBridge
        assert trader._dx_bridge is not None
        assert trader._dx_signal_instruments == [
            "BTC-PERPETUAL",
            "ETH-PERPETUAL",
        ]
        assert trader._dx_position_stale_s == 30.0

        # Hawkes (baseline intensity = mu from config)
        assert trader._execution_alpha.hawkes_estimator is not None
        assert trader.hawkes_intensity >= 0.0

        # Timing
        assert trader._execution_alpha.timing_analyzer is not None

        # MakerTaker
        assert trader._execution_alpha.maker_taker_optimizer is not None

        # ExecutionML (empty model_path → not loaded)
        assert trader._execution_alpha.execution_ml is None

    def test_modules_not_attached_when_disabled(
        self,
        close_factory_scoreboard_workers: None,  # (#1830) drains the scoreboard-worker
    ) -> None:
        """With default config, no execution modules are attached."""
        from sibyl.cli.factory import create_live_trader

        cfg = SibylConfig()
        cfg.paper_mode = True

        with patch(
            "sibyl.domains.crypto.data.fetcher.CryptoDataFetcher",
            autospec=True,
        ):
            trader = create_live_trader(
                cfg,
                strategy="directional",
                domain="crypto",
                exchange="kalshi",
                paper=True,
            )

        assert isinstance(trader, LiveTrader)
        assert trader._dx_bridge is None
        assert trader._execution_alpha.hawkes_estimator is None
        assert trader._execution_alpha.timing_analyzer is None
        assert trader._execution_alpha.maker_taker_optimizer is None
        assert trader._execution_alpha.execution_ml is None

    def test_hawkes_intensity_after_update(
        self,
        execution_config: SibylConfig,
        close_factory_scoreboard_workers: None,  # (#1830) drains the scoreboard-worker
    ) -> None:
        """HawkesEstimator returns nonzero intensity after fill events."""
        import time

        from sibyl.cli.factory import create_live_trader

        with patch(
            "sibyl.domains.crypto.data.fetcher.CryptoDataFetcher",
            autospec=True,
        ):
            trader = create_live_trader(
                execution_config,
                strategy="directional",
                domain="crypto",
                exchange="kalshi",
                paper=True,
            )

        # Simulate fill events
        now = time.monotonic()
        trader._execution_alpha.hawkes_estimator.update(t=now)
        trader._execution_alpha.hawkes_estimator.update(t=now + 0.01)

        intensity = trader.hawkes_intensity
        assert intensity > 0.0
