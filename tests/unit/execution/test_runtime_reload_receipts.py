"""Reload receipts describe mutations to actual runtime recipients."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sibyl.config.schema import SibylConfig
from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy
from sibyl.trading.signal_ensemble import SignalEnsembleStrategy


def trader_fixture(tmp_path):
    trader = object.__new__(LiveTrader)
    trader._sibyl_config = SibylConfig()
    trader._sibyl_config.monitor.enabled = True
    trader._sibyl_config.monitor.overrides_path = str(tmp_path / "book-overrides.json")
    trader._config = LiveTraderConfig()
    trader._config_path = str(tmp_path / "book.toml")
    trader._strategy = DirectionalStrategy(DirectionalConfig(min_edge_cents=5))
    trader._risk_manager = SimpleNamespace(
        kill_switch=SimpleNamespace(is_triggered=False, trigger=Mock())
    )
    return trader


def write_overrides(trader, values):
    from pathlib import Path

    raw = json.dumps({"overrides": values}).encode()
    path = Path(trader._sibyl_config.monitor.overrides_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def test_toml_reload_does_not_relabel_unapplied_risk_config(tmp_path):
    trader = trader_fixture(tmp_path)
    old_bankroll = trader._sibyl_config.risk.bankroll_cents
    (tmp_path / "book.toml").write_text(
        "[trader]\npoll_interval_seconds = 17.0\n[risk]\nbankroll_cents = 123456\n"
    )
    trader._apply_config_reload()
    assert trader._config.poll_interval_seconds == 17.0
    assert trader._sibyl_config.risk.bankroll_cents == old_bankroll
    report = trader._config_reload_report
    assert report["applied"] == {"trader.poll_interval_seconds": 17.0}
    assert "risk.bankroll_cents" in report["restart_required"]


def test_configured_override_path_and_actual_values_are_acknowledged(tmp_path):
    trader = trader_fixture(tmp_path)
    digest = write_overrides(trader, {"min_edge_cents": 19, "kelly_fraction_cap": 0.1})
    trader._apply_override_reload()
    assert trader._strategy._config.min_edge_cents == 19
    assert trader._strategy._config.kelly_fraction_cap == 0.1
    assert trader._override_reload_report["source_sha256"] == digest
    assert trader._override_reload_report["status"] == "applied"


@pytest.mark.parametrize("invalid", [-1, 0, 2, float("nan"), float("inf"), True, "0.1"])
def test_invalid_cap_cannot_partially_apply_edge(tmp_path, monkeypatch, invalid):
    trader = trader_fixture(tmp_path)
    # Exercise the old default path too: its invalid cap must not leave edge=19.
    monkeypatch.chdir(tmp_path)
    trader._sibyl_config.monitor.overrides_path = str(tmp_path / "data/monitor_overrides.json")
    write_overrides(trader, {"min_edge_cents": 19, "kelly_fraction_cap": invalid})
    trader._apply_override_reload()
    assert trader._strategy._config.min_edge_cents == 5
    assert trader._strategy._config.kelly_fraction_cap == 0.25
    assert trader._override_reload_report["status"] == "rejected"


def test_missing_override_restores_baseline_after_previous_apply(tmp_path):
    trader = trader_fixture(tmp_path)
    baseline = trader._sibyl_config.strategies.directional
    write_overrides(trader, {"min_edge_cents": 19, "kelly_fraction_cap": 0.1})
    trader._apply_override_reload()
    (tmp_path / "book-overrides.json").unlink()
    trader._apply_override_reload()
    assert trader._strategy._config.min_edge_cents == baseline.min_edge_cents
    assert trader._strategy._config.kelly_fraction_cap == baseline.kelly_fraction_cap
    assert trader._override_reload_report["source_sha256"] is None


def test_wrapped_directional_leaves_receive_valid_override(tmp_path):
    trader = trader_fixture(tmp_path)
    first = trader._strategy
    second = DirectionalStrategy(DirectionalConfig(min_edge_cents=7))
    # Real ensemble; transparent wrapper mirrors the weather wrapper's seam.
    trader._strategy = SimpleNamespace(_child=SignalEnsembleStrategy(strategies=[first, second]))
    write_overrides(trader, {"min_edge_cents": 19})
    trader._apply_override_reload()
    assert first._config.min_edge_cents == second._config.min_edge_cents == 19
    assert trader._override_reload_report["recipient_count"] == 2


def test_disabled_monitor_does_not_apply_numeric_overrides(tmp_path):
    trader = trader_fixture(tmp_path)
    trader._sibyl_config.monitor.enabled = False
    write_overrides(trader, {"min_edge_cents": 19})
    trader._apply_override_reload()
    assert trader._strategy._config.min_edge_cents == 5
    assert trader._override_reload_report["status"] == "monitor_disabled"


def test_false_kill_flag_never_clears_risk_trip(tmp_path):
    trader = trader_fixture(tmp_path)
    kill = trader._risk_manager.kill_switch
    kill.is_triggered = True
    kill.clear = Mock()
    write_overrides(trader, {"kill_switch_active": False})
    trader._apply_override_reload()
    kill.clear.assert_not_called()
    assert trader._override_reload_report["unapplied"] == ["kill_switch_active"]


@pytest.mark.parametrize("payload", ["[]", "null", '{"overrides": []}', "not JSON"])
def test_malformed_sidecar_preserves_runtime_values(tmp_path, payload):
    trader = trader_fixture(tmp_path)
    (tmp_path / "book-overrides.json").write_text(payload)
    trader._apply_override_reload()
    assert trader._strategy._config.min_edge_cents == 5
    assert trader._override_reload_report["status"] == "rejected"


def test_unsupported_fields_are_not_acknowledged_as_applied(tmp_path):
    trader = trader_fixture(tmp_path)
    write_overrides(trader, {"min_edge_cents": 19, "paper_spread_cents": 7})
    trader._apply_override_reload()
    assert trader._override_reload_report["status"] == "partial"
    assert trader._override_reload_report["unapplied"] == ["paper_spread_cents"]
    assert "paper_spread_cents" not in trader._override_reload_report["applied"]


def test_reload_observations_reach_actual_runtime_receipt(tmp_path, monkeypatch):
    from sibyl.supervisor import runtime_receipts

    trader = trader_fixture(tmp_path)
    monkeypatch.setattr(
        runtime_receipts,
        "process_identity",
        lambda pid, **kwargs: {"pid": pid, "boot_id": "fixture", "start_ticks": "1"},
    )
    receipt = runtime_receipts.RuntimeReceipt(
        directory=tmp_path / "controls",
        book_id=str(tmp_path / "book-state.json"),
        config_path=trader._config_path,
        config_sha256="a" * 64,
        domains=["nfl"],
        mode="paper",
    )
    trader._runtime_receipt = receipt
    trader._domain_registry = None
    trader._running = True
    digest = write_overrides(trader, {"min_edge_cents": 19})
    trader._apply_override_reload()
    emitted = json.loads(receipt.path.read_text())
    assert emitted["reloads"]["overrides"]["source_sha256"] == digest
    assert emitted["reloads"]["overrides"]["applied"]["min_edge_cents"] == 19
    assert emitted["config_identity_scope"] == "declared_input"


def test_reload_bookkeeping_does_not_change_declared_config_identity():
    from datetime import UTC, datetime

    from sibyl.supervisor.runtime_receipts import config_digest

    config = SibylConfig()
    before = config_digest(config)
    config._reload_count += 1
    config._last_reload_at = datetime.now(UTC)
    assert config_digest(config) == before


def test_structural_toml_changes_require_restart_without_claiming_application(tmp_path):
    from sibyl.config.schema import DomainConfig

    trader = trader_fixture(tmp_path)
    trader._sibyl_config.domains["nfl"] = DomainConfig(model_dir="original")
    trader._sibyl_config.monitor.enabled = False
    (tmp_path / "book.toml").write_text(
        '[domains.nfl]\nmodel_dir = "replacement"\n[monitor]\nenabled = true\n'
    )
    trader._apply_config_reload()
    report = trader._config_reload_report
    assert "domains.nfl.model_dir" in report["restart_required"]
    assert "monitor.enabled" in report["restart_required"]
    assert trader._sibyl_config.domains["nfl"].model_dir == "original"
    assert report["status"] == "restart_required"


def test_stop_request_requires_observed_risk_latch(tmp_path):
    trader = trader_fixture(tmp_path)
    write_overrides(trader, {"kill_switch_active": True})
    # A failed/no-op risk integration must not receive a successful receipt.
    trader._apply_override_reload()
    assert "kill_switch_active" not in trader._override_reload_report["applied"]
    assert "kill_switch_active" in trader._override_reload_report["unapplied"]


def test_dangling_sidecar_is_not_an_override_clear(tmp_path):
    trader = trader_fixture(tmp_path)
    write_overrides(trader, {"min_edge_cents": 19, "kelly_fraction_cap": 0.1})
    trader._apply_override_reload()
    path = tmp_path / "book-overrides.json"
    path.unlink()
    path.symlink_to(tmp_path / "absent")
    trader._apply_override_reload()
    assert trader._strategy._config.min_edge_cents == 19
    assert trader._strategy._config.kelly_fraction_cap == 0.1
    assert trader._override_reload_report["status"] == "rejected"


def test_fifo_override_cannot_block_the_reload_loop(tmp_path):
    import os
    import subprocess
    import sys

    path = tmp_path / "fifo"
    os.mkfifo(path)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
from pathlib import Path
import sys
from sibyl.execution.runtime_reload import _read_snapshot
try:
    _read_snapshot(Path(sys.argv[1]))
except ValueError:
    pass
else:
    raise AssertionError('FIFO accepted')
""",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=3,
    )
    assert result.returncode == 0, result.stderr


def test_oversized_sidecar_does_not_change_parameters(tmp_path):
    trader = trader_fixture(tmp_path)
    (tmp_path / "book-overrides.json").write_text(" " * 65537)
    trader._apply_override_reload()
    assert trader._strategy._config.min_edge_cents == 5
    assert trader._override_reload_report["status"] == "rejected"


@pytest.mark.parametrize("layer", ["system", "user", "project", "explicit", "env"])
def test_fifo_in_any_toml_layer_cannot_block_reload(tmp_path, layer):
    import os
    import subprocess
    import sys

    os.mkfifo(tmp_path / "fifo")
    (tmp_path / "book.toml").write_text("[trader]\npoll_interval_seconds = 17\n")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from sibyl.config import loader
from sibyl.config.schema import SibylConfig
from sibyl.execution.runtime_reload import reload_toml
root, layer = Path(sys.argv[1]), sys.argv[2]
for name in ('SYSTEM', 'USER', 'PROJECT'):
    setattr(loader, '_' + name + '_CONFIG', root / name)
os.environ.pop('SIBYL_CONFIG', None)
path = root / 'book.toml'
if layer == 'explicit':
    path = root / 'fifo'
elif layer == 'env':
    os.environ['SIBYL_CONFIG'] = str(root / 'fifo')
else:
    setattr(loader, '_' + layer.upper() + '_CONFIG', root / 'fifo')
trader = SimpleNamespace(_sibyl_config=SibylConfig(), _config_path=path,
                         _config=SimpleNamespace(poll_interval_seconds=31))
report = reload_toml(trader)
assert report['status'] == 'rejected', report
assert trader._config.poll_interval_seconds == 31
assert trader._sibyl_config._reload_count == 0
""",
            str(tmp_path),
            layer,
        ],
        capture_output=True,
        text=True,
        timeout=3,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("kind", ["dangling", "oversized", "directory"])
def test_invalid_optional_toml_layer_preserves_runtime(tmp_path, monkeypatch, kind):
    from sibyl.config import loader

    trader = trader_fixture(tmp_path)
    original = trader._config.poll_interval_seconds
    (tmp_path / "book.toml").write_text("[trader]\npoll_interval_seconds = 17\n")
    path = tmp_path / "optional.toml"
    if kind == "dangling":
        path.symlink_to(tmp_path / "absent")
    elif kind == "oversized":
        path.write_bytes(b" " * 65537)
    else:
        path.mkdir()
    monkeypatch.setattr(loader, "_SYSTEM_CONFIG", path)
    trader._apply_config_reload()
    assert trader._config_reload_report["status"] == "rejected"
    assert trader._config.poll_interval_seconds == original
