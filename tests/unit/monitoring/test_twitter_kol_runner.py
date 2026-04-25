"""Smoke tests for scripts/twitter_kol_daily.py runner.

Verifies the runner module imports, parses the TOML config, and
dispatches to ``TwitterKOLMonitor.run_once`` with the expected wiring.
HTTP / network dependencies are fully mocked.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNNER_PATH = REPO_ROOT / "scripts" / "twitter_kol_daily.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("twitter_kol_daily", RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def runner():
    return _load_runner()


@pytest.fixture
def sample_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "twitter_kol.toml"
    cfg.write_text(
        """
[monitor]
poll_interval_s = 60.0
sentiment_shift_threshold = 0.4
ipc_dir = "{ipc}"
mirror_base_url = "https://twstalker.example"
enabled = true

[[kols]]
handle = "TestKol1"
name = "Test One"
domain_focus = ["crypto"]
weight = 1.0

[[kols]]
handle = "TestKol2"
name = "Test Two"
domain_focus = ["economics"]
weight = 2.0
""".format(ipc=str(tmp_path / "ipc"))
    )
    return cfg


def test_runner_module_imports(runner) -> None:
    """Module loads cleanly — no import errors at top level."""
    assert hasattr(runner, "run_once")
    assert hasattr(runner, "_build_monitor")
    assert hasattr(runner, "app")


def test_build_monitor_parses_config(runner, sample_config: Path) -> None:
    """``_build_monitor`` reads the TOML and constructs a TwitterKOLMonitor."""
    monitor = runner._build_monitor(sample_config)
    # Two KOL profiles loaded, with weights honored.
    handles = sorted(k.handle for k in monitor.kols)
    assert handles == ["TestKol1", "TestKol2"]
    weight_map = {k.handle: k.weight for k in monitor.kols}
    assert weight_map["TestKol2"] == pytest.approx(2.0)
    # Config knobs propagated.
    assert monitor.config.sentiment_shift_threshold == pytest.approx(0.4)
    assert monitor.config.mirror_base_url == "https://twstalker.example"


def test_build_monitor_missing_config_falls_back(runner, tmp_path: Path) -> None:
    """Missing config falls back to DEFAULT_KOLS, no crash."""
    monitor = runner._build_monitor(tmp_path / "nope.toml")
    assert len(monitor.kols) >= 1


def test_run_once_dispatches_to_monitor(runner, sample_config: Path, monkeypatch) -> None:
    """``run_once`` builds a monitor and calls run_once on it.

    We patch ``_build_monitor`` to inject a MagicMock so we don't hit
    the network. The mock surfaces a fake KOLSignal-like return value.
    """
    fake_signal = MagicMock(
        kol_snapshots=[MagicMock(handle="TestKol1"), MagicMock(handle="TestKol2")],
        consensus_sentiment=0.42,
        regime_shift_detected=True,
        shift_direction="bullish",
        updated_at="2026-04-24T04:00:00+00:00",
    )

    fake_monitor = MagicMock()
    fake_monitor.config.enabled = True
    fake_monitor.kols = ["TestKol1", "TestKol2"]
    fake_monitor.run_once.return_value = fake_signal

    monkeypatch.setattr(runner, "_build_monitor", lambda _p: fake_monitor)

    summary = runner.run_once(sample_config)

    fake_monitor.run_once.assert_called_once()
    assert summary["status"] == "ok"
    assert summary["kols"] == 2
    assert summary["snapshots"] == 2
    assert summary["consensus_sentiment"] == pytest.approx(0.42)
    assert summary["regime_shift_detected"] is True
    assert summary["shift_direction"] == "bullish"


def test_run_once_respects_disabled_flag(runner, sample_config: Path, monkeypatch) -> None:
    """When config.enabled=False, runner short-circuits without scraping."""
    fake_monitor = MagicMock()
    fake_monitor.config.enabled = False
    fake_monitor.kols = []
    monkeypatch.setattr(runner, "_build_monitor", lambda _p: fake_monitor)

    summary = runner.run_once(sample_config)

    fake_monitor.run_once.assert_not_called()
    assert summary["status"] == "disabled"


def test_run_once_full_path_with_mocked_http(runner, sample_config: Path) -> None:
    """End-to-end with a mocked httpx-style client → IPC file written."""
    from sibyl.monitoring.twitter_kol_monitor import (
        KOLMonitorConfig,
        KOLProfile,
        TwitterKOLMonitor,
    )

    mock_resp = MagicMock()
    mock_resp.text = (
        '<div class="tweet-content media-body">'
        "BTC bullish breakout confirmed huge rally going long</div>"
    )
    mock_resp.raise_for_status = MagicMock()
    mock_client = MagicMock()
    mock_client.get.return_value = mock_resp

    ipc_dir = sample_config.parent / "ipc_smoke"
    cfg = KOLMonitorConfig(ipc_dir=str(ipc_dir))
    monitor = TwitterKOLMonitor(
        config=cfg,
        kols=[KOLProfile(handle="x", name="X")],
        http_client=mock_client,
    )
    signal = monitor.run_once()
    assert signal.updated_at != ""
    assert (ipc_dir / "kol_signals.json").exists()
