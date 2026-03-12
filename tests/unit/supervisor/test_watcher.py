"""Tests for SupervisorWatcher."""

from __future__ import annotations

import json

import pytest

from sibyl.supervisor.config import SupervisorConfig
from sibyl.supervisor.state import SupervisorState
from sibyl.supervisor.watcher import SupervisorWatcher, _load_paper_states


def _write_paper_state(
    data_dir,
    filename,
    *,
    equity=100_000,
    initial=100_000,
    trades=10,
    wins=5,
    positions=None,
    kill_switch=False,
):
    """Helper to write a paper state file."""
    state = {
        "initial_equity_cents": initial,
        "cash_cents": equity,
        "unrealized_pnl_cents": 0,
        "day_start_equity_cents": initial,
        "trade_count": trades,
        "winning_trades": wins,
        "positions": positions or {},
        "start_time": "2026-03-01T00:00:00+00:00",
        "pnl_history": [],
    }
    if kill_switch:
        state["kill_switch_active"] = True
    (data_dir / filename).write_text(json.dumps(state))


def _write_settlements(data_dir, events):
    """Helper to write settlements.jsonl."""
    path = data_dir / "settlements.jsonl"
    with path.open("w") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")


class TestLoadPaperStates:
    def test_loads_known_domains(self, tmp_path):
        _write_paper_state(tmp_path, "paper_economics_state.json")
        _write_paper_state(tmp_path, "paper_nhl_state.json")
        metrics = _load_paper_states(tmp_path)
        assert "economics" in metrics
        assert "nhl" in metrics

    def test_skips_unknown_files(self, tmp_path):
        _write_paper_state(tmp_path, "paper_unknown_state.json")
        metrics = _load_paper_states(tmp_path)
        assert len(metrics) == 0

    def test_drawdown_calculation(self, tmp_path):
        _write_paper_state(tmp_path, "paper_crypto_state.json", equity=85_000, initial=100_000)
        metrics = _load_paper_states(tmp_path)
        assert abs(metrics["crypto"]["drawdown_pct"] - 0.15) < 0.001

    def test_win_rate(self, tmp_path):
        _write_paper_state(tmp_path, "paper_nfl_state.json", trades=20, wins=12)
        metrics = _load_paper_states(tmp_path)
        assert abs(metrics["nfl"]["win_rate"] - 0.6) < 0.001


class TestSupervisorWatcher:
    def test_basic_cycle(self, tmp_path):
        """Watcher cycle completes with no crashes."""
        state_path = tmp_path / "state.json"
        log_path = tmp_path / "log.jsonl"

        config = SupervisorConfig(
            state_path=str(state_path),
            log_path=str(log_path),
            dry_run=True,
        )
        _write_paper_state(tmp_path, "paper_economics_state.json")

        watcher = SupervisorWatcher(config=config, data_dir=str(tmp_path))
        summary = watcher.run_cycle()

        assert "economics" in summary["domains_scanned"]
        assert "timestamp" in summary
        assert state_path.exists()
        assert log_path.exists()

    def test_refit_trigger_fires_on_low_accuracy(self, tmp_path):
        """Bad settlements trigger a PendingRefit."""
        state_path = tmp_path / "state.json"
        log_path = tmp_path / "log.jsonl"

        config = SupervisorConfig(
            state_path=str(state_path),
            log_path=str(log_path),
            default_min_observations=5,
            dry_run=True,
        )
        _write_paper_state(tmp_path, "paper_crypto_state.json")

        # Write settlements where model is wrong every time
        events = []
        for i in range(10):
            events.append(
                {
                    "contract_id": f"test_{i}",
                    "predicted_prob": 0.8,
                    "outcome": False,
                    "realized_pnl_cents": -50,
                    "side": "yes",
                    "domain": "crypto",
                    "settled_at": f"2026-03-0{min(i + 1, 9)}T00:00:00+00:00",
                }
            )
        _write_settlements(tmp_path, events)

        watcher = SupervisorWatcher(config=config, data_dir=str(tmp_path))
        summary = watcher.run_cycle()

        assert "crypto" in summary["new_refits"]
        state = SupervisorState.load(state_path)
        assert len(state.pending_refits) == 1
        assert state.pending_refits[0].domain == "crypto"

    def test_cooldown_prevents_duplicate_refit(self, tmp_path):
        """Domain in cooldown should not get a new refit queued."""
        state_path = tmp_path / "state.json"
        log_path = tmp_path / "log.jsonl"

        # Pre-populate state with active cooldown
        state = SupervisorState()
        state.set_cooldown("crypto", "2099-01-01T00:00:00+00:00")
        state.save(state_path)

        config = SupervisorConfig(
            state_path=str(state_path),
            log_path=str(log_path),
            default_min_observations=5,
            dry_run=True,
        )
        _write_paper_state(tmp_path, "paper_crypto_state.json")

        # Bad settlements
        events = [
            {
                "contract_id": f"t_{i}",
                "predicted_prob": 0.8,
                "outcome": False,
                "realized_pnl_cents": -50,
                "side": "yes",
                "domain": "crypto",
                "settled_at": "2026-03-01T00:00:00+00:00",
            }
            for i in range(10)
        ]
        _write_settlements(tmp_path, events)

        watcher = SupervisorWatcher(config=config, data_dir=str(tmp_path))
        summary = watcher.run_cycle()

        assert "crypto" not in summary["new_refits"]

    def test_emergency_pause_on_drawdown(self, tmp_path):
        """Emergency drawdown triggers pause intervention."""
        state_path = tmp_path / "state.json"
        log_path = tmp_path / "log.jsonl"

        config = SupervisorConfig(
            state_path=str(state_path),
            log_path=str(log_path),
            emergency_drawdown_pct=0.10,
            dry_run=True,
        )
        # 20% drawdown
        _write_paper_state(tmp_path, "paper_crypto_state.json", equity=80_000, initial=100_000)

        watcher = SupervisorWatcher(config=config, data_dir=str(tmp_path))
        summary = watcher.run_cycle()

        assert "crypto" in summary["emergencies"]
        state = SupervisorState.load(state_path)
        assert len(state.interventions) == 1
        assert state.interventions[0].trigger == "emergency_drawdown"
        assert "dry_run" in state.interventions[0].action

    def test_no_domains_is_clean(self, tmp_path):
        """Empty data directory produces clean cycle."""
        state_path = tmp_path / "state.json"
        log_path = tmp_path / "log.jsonl"

        config = SupervisorConfig(
            state_path=str(state_path),
            log_path=str(log_path),
        )
        watcher = SupervisorWatcher(config=config, data_dir=str(tmp_path))
        summary = watcher.run_cycle()

        assert summary["domains_scanned"] == []
        assert summary["new_refits"] == []

    def test_trigger_state_persisted(self, tmp_path):
        """Refit trigger state saved to data/refit_triggers/."""
        state_path = tmp_path / "state.json"
        log_path = tmp_path / "log.jsonl"

        config = SupervisorConfig(
            state_path=str(state_path),
            log_path=str(log_path),
        )
        _write_paper_state(tmp_path, "paper_nhl_state.json")

        watcher = SupervisorWatcher(config=config, data_dir=str(tmp_path))
        watcher.run_cycle()

        trigger_file = tmp_path / "refit_triggers" / "nhl.json"
        assert trigger_file.exists()
        data = json.loads(trigger_file.read_text())
        assert data["domain"] == "nhl"
