"""Tests for InterventionTracker."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sibyl.supervisor.intervention_tracker import InterventionTracker
from sibyl.supervisor.state import Intervention, SupervisorState


class TestInterventionTracker:
    def test_evaluates_old_intervention(self):
        """Intervention older than 7 days gets evaluated."""
        state = SupervisorState()
        old_ts = (datetime.now(UTC) - timedelta(days=10)).isoformat()
        state.record_intervention(
            Intervention(
                timestamp=old_ts,
                domain="crypto",
                trigger="refit_accuracy",
                action="retrain",
                pre_metrics={"drawdown_pct": 0.10, "win_rate": 0.50},
            )
        )

        tracker = InterventionTracker()
        evaluated = tracker.evaluate_pending(
            state,
            {
                "crypto": {
                    "drawdown_pct": 0.05,
                    "win_rate": 0.55,
                    "equity_cents": 100_000,
                    "trade_count": 20,
                },
            },
        )

        assert evaluated == 1
        assert state.interventions[0].outcome == "improved"

    def test_skips_recent_intervention(self):
        """Intervention less than 7 days old stays pending."""
        state = SupervisorState()
        recent_ts = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        state.record_intervention(
            Intervention(
                timestamp=recent_ts,
                domain="crypto",
                trigger="refit_accuracy",
                action="retrain",
                pre_metrics={"drawdown_pct": 0.10, "win_rate": 0.50},
            )
        )

        tracker = InterventionTracker()
        evaluated = tracker.evaluate_pending(
            state,
            {
                "crypto": {"drawdown_pct": 0.05, "win_rate": 0.55},
            },
        )

        assert evaluated == 0
        assert state.interventions[0].outcome == "pending"

    def test_worsened_outcome(self):
        """Worse metrics → 'worsened' outcome."""
        state = SupervisorState()
        old_ts = (datetime.now(UTC) - timedelta(days=10)).isoformat()
        state.record_intervention(
            Intervention(
                timestamp=old_ts,
                domain="crypto",
                trigger="refit_accuracy",
                action="retrain",
                pre_metrics={"drawdown_pct": 0.05, "win_rate": 0.55},
            )
        )

        tracker = InterventionTracker()
        tracker.evaluate_pending(
            state,
            {
                "crypto": {
                    "drawdown_pct": 0.12,
                    "win_rate": 0.50,
                    "equity_cents": 90_000,
                    "trade_count": 20,
                },
            },
        )

        assert state.interventions[0].outcome == "worsened"

    def test_neutral_outcome(self):
        """Similar metrics → 'neutral' outcome."""
        state = SupervisorState()
        old_ts = (datetime.now(UTC) - timedelta(days=10)).isoformat()
        state.record_intervention(
            Intervention(
                timestamp=old_ts,
                domain="crypto",
                trigger="refit_accuracy",
                action="retrain",
                pre_metrics={"drawdown_pct": 0.10, "win_rate": 0.50},
            )
        )

        tracker = InterventionTracker()
        tracker.evaluate_pending(
            state,
            {
                "crypto": {
                    "drawdown_pct": 0.10,
                    "win_rate": 0.51,
                    "equity_cents": 100_000,
                    "trade_count": 20,
                },
            },
        )

        assert state.interventions[0].outcome == "neutral"

    def test_missing_domain_neutral(self):
        """Domain not in current metrics → 'neutral'."""
        state = SupervisorState()
        old_ts = (datetime.now(UTC) - timedelta(days=10)).isoformat()
        state.record_intervention(
            Intervention(
                timestamp=old_ts,
                domain="nfl",
                trigger="refit_accuracy",
                action="retrain",
                pre_metrics={"drawdown_pct": 0.05},
            )
        )

        tracker = InterventionTracker()
        tracker.evaluate_pending(state, {})

        assert state.interventions[0].outcome == "neutral"

    def test_skips_already_evaluated(self):
        """Already-evaluated intervention not re-evaluated."""
        state = SupervisorState()
        old_ts = (datetime.now(UTC) - timedelta(days=10)).isoformat()
        iv = Intervention(
            timestamp=old_ts,
            domain="crypto",
            trigger="refit_accuracy",
            action="retrain",
            pre_metrics={"drawdown_pct": 0.10},
            outcome="improved",
        )
        state.record_intervention(iv)

        tracker = InterventionTracker()
        evaluated = tracker.evaluate_pending(
            state,
            {
                "crypto": {
                    "drawdown_pct": 0.20,
                    "win_rate": 0.40,
                    "equity_cents": 80_000,
                    "trade_count": 20,
                },
            },
        )

        assert evaluated == 0
        assert state.interventions[0].outcome == "improved"  # Unchanged

    def test_summarize_track_record(self):
        """Track record summary groups by trigger type."""
        interventions = [
            Intervention(
                timestamp="t1",
                domain="crypto",
                trigger="refit_accuracy",
                action="retrain",
                outcome="improved",
            ),
            Intervention(
                timestamp="t2",
                domain="nfl",
                trigger="refit_accuracy",
                action="retrain",
                outcome="worsened",
            ),
            Intervention(
                timestamp="t3",
                domain="crypto",
                trigger="emergency_drawdown",
                action="pause",
                outcome="improved",
            ),
        ]
        record = InterventionTracker.summarize_track_record(interventions)

        assert record["refit_accuracy"]["improved"] == 1
        assert record["refit_accuracy"]["worsened"] == 1
        assert record["emergency_drawdown"]["improved"] == 1
