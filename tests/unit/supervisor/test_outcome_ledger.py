"""Tests for the supervisor outcome ledger (SSL substrate)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.supervisor.outcome_ledger import (
    EVALUATION_HORIZONS_HOURS,
    append_outcome,
    horizon_hours_for,
    intervention_to_jsonl_row,
    load_ledger,
    summarize,
)
from sibyl.supervisor.state import Intervention


def _iv(
    *,
    domain: str = "crypto",
    trigger: str = "emergency_drawdown",
    action: str = "pause",
    outcome: str = "improved",
    pre_dd: float = 0.18,
    post_dd: float = 0.12,
    pre_eq: int = 8200,
    post_eq: int = 8800,
    timestamp: str | None = None,
) -> Intervention:
    return Intervention(
        timestamp=timestamp or datetime.now(UTC).isoformat(),
        domain=domain,
        trigger=trigger,
        action=action,
        details={"threshold": 0.15},
        pre_metrics={"drawdown_pct": pre_dd, "equity_cents": pre_eq, "win_rate": 0.4},
        post_metrics={"drawdown_pct": post_dd, "equity_cents": post_eq, "win_rate": 0.45},
        outcome=outcome,
    )


class TestHorizons:
    def test_horizon_known_trigger(self):
        assert horizon_hours_for("emergency_drawdown") == 24.0
        assert horizon_hours_for("calibration_drift") == 72.0
        assert horizon_hours_for("refit_accuracy") == 168.0

    def test_horizon_default_for_unknown(self):
        assert horizon_hours_for("zzz_unknown") == 168.0

    def test_horizons_dict_complete(self):
        # Every supervisor trigger we currently emit should have an
        # explicit entry. Future triggers fall back to the 7-day default,
        # but the safer triggers should be calibrated explicitly.
        for trigger in ("emergency_drawdown", "calibration_drift"):
            assert trigger in EVALUATION_HORIZONS_HOURS


class TestAppendOutcome:
    def test_append_writes_one_row(self, tmp_path: Path):
        ledger = tmp_path / "outcomes.jsonl"
        append_outcome(_iv(), ledger_path=ledger)
        rows = load_ledger(ledger)
        assert len(rows) == 1
        row = rows[0]
        assert row["domain"] == "crypto"
        assert row["trigger"] == "emergency_drawdown"
        assert row["outcome"] == "improved"
        assert row["horizon_hours"] == 24.0
        # Deltas computed correctly: -0.06 dd, +600 eq.
        assert row["deltas"]["drawdown_pct"] == -0.06
        assert row["deltas"]["equity_cents"] == 600.0

    def test_pending_skipped(self, tmp_path: Path):
        ledger = tmp_path / "outcomes.jsonl"
        append_outcome(_iv(outcome="pending"), ledger_path=ledger)
        assert load_ledger(ledger) == []

    def test_idempotent_at_natural_key(self, tmp_path: Path):
        # Re-appending the same intervention shouldn't duplicate.
        ledger = tmp_path / "outcomes.jsonl"
        iv = _iv(timestamp="2026-04-26T12:00:00+00:00")
        append_outcome(iv, ledger_path=ledger)
        append_outcome(iv, ledger_path=ledger)
        append_outcome(iv, ledger_path=ledger)
        assert len(load_ledger(ledger)) == 1

    def test_different_triggers_distinct_rows(self, tmp_path: Path):
        ledger = tmp_path / "outcomes.jsonl"
        ts = datetime.now(UTC).isoformat()
        append_outcome(_iv(timestamp=ts, trigger="emergency_drawdown"), ledger_path=ledger)
        append_outcome(_iv(timestamp=ts, trigger="calibration_drift"), ledger_path=ledger)
        assert len(load_ledger(ledger)) == 2

    def test_creates_parent_dir(self, tmp_path: Path):
        ledger = tmp_path / "deep" / "nested" / "outcomes.jsonl"
        append_outcome(_iv(), ledger_path=ledger)
        assert ledger.exists()


class TestLoadLedger:
    def test_missing_returns_empty(self, tmp_path: Path):
        assert load_ledger(tmp_path / "nope.jsonl") == []

    def test_skips_blank_lines(self, tmp_path: Path):
        ledger = tmp_path / "outcomes.jsonl"
        ledger.write_text("\n" + json.dumps({"x": 1}) + "\n\n")
        rows = load_ledger(ledger)
        assert len(rows) == 1
        assert rows[0]["x"] == 1

    def test_skips_malformed_lines(self, tmp_path: Path):
        ledger = tmp_path / "outcomes.jsonl"
        ledger.write_text(
            json.dumps({"a": 1}) + "\n" + "this is not json\n" + json.dumps({"a": 2}) + "\n"
        )
        rows = load_ledger(ledger)
        assert [r["a"] for r in rows] == [1, 2]


class TestSummarize:
    def test_aggregation_groups_by_domain_trigger(self, tmp_path: Path):
        ledger = tmp_path / "outcomes.jsonl"
        # 3 crypto/emergency: 2 improved, 1 worsened
        for outcome, post_dd in [
            ("improved", 0.10),
            ("improved", 0.12),
            ("worsened", 0.20),
        ]:
            append_outcome(
                _iv(
                    domain="crypto",
                    trigger="emergency_drawdown",
                    outcome=outcome,
                    post_dd=post_dd,
                    timestamp=datetime.now(UTC).isoformat() + f".{post_dd}",
                ),
                ledger_path=ledger,
            )
        # 1 nhl/calibration: neutral
        append_outcome(
            _iv(domain="nhl", trigger="calibration_drift", outcome="neutral"),
            ledger_path=ledger,
        )

        summary = summarize(load_ledger(ledger))
        crypto = summary["crypto:emergency_drawdown"]
        assert crypto["n"] == 3
        assert crypto["improved"] == 2
        assert crypto["worsened"] == 1
        assert crypto["improve_rate"] == 2 / 3
        # Mean drawdown delta: (0.10-0.18 + 0.12-0.18 + 0.20-0.18) / 3
        assert abs(crypto["mean_dd_delta"] - ((-0.08 - 0.06 + 0.02) / 3)) < 1e-9

        nhl = summary["nhl:calibration_drift"]
        assert nhl["n"] == 1
        assert nhl["neutral"] == 1

    def test_empty_summary_for_empty_input(self):
        assert summarize([]) == {}


class TestInterventionToJsonlRow:
    def test_includes_horizon(self):
        row = intervention_to_jsonl_row(_iv(trigger="calibration_drift"))
        assert row["horizon_hours"] == 72.0
        assert row["domain"] == "crypto"


class TestEvaluatePendingWritesLedger:
    """End-to-end: tracker.evaluate_pending should write a ledger row."""

    def test_horizon_elapsed_writes_row(self, tmp_path: Path):
        from sibyl.supervisor.intervention_tracker import InterventionTracker
        from sibyl.supervisor.state import SupervisorState

        ledger = tmp_path / "outcomes.jsonl"
        # Old enough to evaluate (>24h for emergency_drawdown).
        old_ts = (datetime.now(UTC) - timedelta(hours=30)).isoformat()
        iv = _iv(outcome="pending", timestamp=old_ts)
        state = SupervisorState(interventions=[iv])
        tracker = InterventionTracker(ledger_path=str(ledger))

        n = tracker.evaluate_pending(
            state,
            {
                "crypto": {
                    "drawdown_pct": 0.10,
                    "equity_cents": 9100,
                    "win_rate": 0.5,
                    "trade_count": 5,
                }
            },
        )
        assert n == 1
        rows = load_ledger(ledger)
        assert len(rows) == 1
        assert rows[0]["outcome"] == "improved"

    def test_horizon_not_elapsed_no_write(self, tmp_path: Path):
        from sibyl.supervisor.intervention_tracker import InterventionTracker
        from sibyl.supervisor.state import SupervisorState

        ledger = tmp_path / "outcomes.jsonl"
        # Within the 24h window — should not be evaluated yet.
        recent_ts = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        iv = _iv(outcome="pending", timestamp=recent_ts)
        state = SupervisorState(interventions=[iv])
        tracker = InterventionTracker(ledger_path=str(ledger))

        n = tracker.evaluate_pending(state, {"crypto": {}})
        assert n == 0
        assert load_ledger(ledger) == []

    def test_missing_domain_marks_neutral_and_writes(self, tmp_path: Path):
        from sibyl.supervisor.intervention_tracker import InterventionTracker
        from sibyl.supervisor.state import SupervisorState

        ledger = tmp_path / "outcomes.jsonl"
        old_ts = (datetime.now(UTC) - timedelta(hours=30)).isoformat()
        iv = _iv(outcome="pending", timestamp=old_ts)
        state = SupervisorState(interventions=[iv])
        tracker = InterventionTracker(ledger_path=str(ledger))

        # Empty current_metrics — domain went silent.
        n = tracker.evaluate_pending(state, {})
        assert n == 1
        rows = load_ledger(ledger)
        assert rows[0]["outcome"] == "neutral"
