"""Exercise supervisory readers using actual trader checkpoint writers."""

import json

import pytest

from sibyl.architect.state_collector import StateCollector
from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.drawdown_monitor import DrawdownMonitor
from sibyl.risk.kill_switch import KillSwitch
from sibyl.supervisor.watcher import _load_paper_states


def _read_metrics(data_dir, reader):
    if reader == "architect":
        return vars(StateCollector(data_dir)._collect_paper_states()["nfl"])
    return _load_paper_states(data_dir)["nfl"]


@pytest.mark.parametrize("reader", ["architect", "supervisor"])
@pytest.mark.parametrize("side", [Side.YES, Side.NO, Side.BUY, Side.SELL])
def test_open_position_cost_is_not_a_drawdown(tmp_path, reader, side):
    tracker = PnLTracker(initial_equity_cents=100_000)
    tracker.record_fill("contract", side, 50, 600)
    tracker.update_unrealized_from_market({"contract": 50})
    tracker.save_checkpoint(tmp_path / "paper_nfl_state.json")

    metrics = _read_metrics(tmp_path, reader)
    assert metrics["equity_cents"] == tracker.total_equity_cents == 100_000
    assert metrics["drawdown_pct"] == 0.0


@pytest.mark.parametrize("reader", ["architect", "supervisor"])
def test_supervisor_preserves_initial_capital_loss_policy(tmp_path, reader):
    tracker = PnLTracker(initial_equity_cents=100_000)
    tracker.record_adjustment(20_000)
    drawdown = DrawdownMonitor(initial_equity_cents=100_000)
    drawdown.record_equity(150_000)
    drawdown.record_equity(tracker.total_equity_cents)
    tracker.save_checkpoint(
        tmp_path / "paper_nfl_state.json", drawdown_state=drawdown.snapshot_state()
    )

    metrics = _read_metrics(tmp_path, reader)
    assert metrics["equity_cents"] == 120_000
    # configs/supervisor.toml declares loss from initial equity. The trader's
    # separate high-water-mark gate has already seen the peak; do not redefine
    # the supervisor threshold while correcting its checkpoint inputs.
    assert metrics["drawdown_pct"] == 0.0


@pytest.mark.parametrize("reader", ["architect", "supervisor"])
def test_checkpoint_kill_switch_reaches_brain(tmp_path, reader):
    tracker = PnLTracker(initial_equity_cents=100_000)
    kill_switch = KillSwitch(initial_equity_cents=100_000, domain="nfl")
    kill_switch.trigger("operator pause")
    tracker.save_checkpoint(
        tmp_path / "paper_nfl_state.json", kill_switch_state=kill_switch.snapshot_state()
    )

    assert _read_metrics(tmp_path, reader)["kill_switch"] is True


def test_supervisor_reads_deployed_versioned_weather_checkpoint(tmp_path):
    tracker = PnLTracker(initial_equity_cents=100_000)
    tracker.save_checkpoint(tmp_path / "paper_state_weather_v2.json")
    assert "weather" in _load_paper_states(tmp_path)


@pytest.mark.parametrize("reader", ["architect", "supervisor"])
def test_legacy_summary_without_realized_pnl_keeps_cash_fallback(tmp_path, reader):
    (tmp_path / "paper_nfl_state.json").write_text(
        json.dumps(
            {
                "initial_equity_cents": 100_000,
                "cash_cents": 90_000,
                "unrealized_pnl_cents": 2_000,
                "kill_switch_active": True,
            }
        )
    )
    metrics = _read_metrics(tmp_path, reader)
    assert metrics["equity_cents"] == 92_000
    assert metrics["drawdown_pct"] == pytest.approx(0.08)
    assert metrics["kill_switch"] is True
