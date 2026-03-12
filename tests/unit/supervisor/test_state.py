"""Tests for SupervisorState persistence and operations."""

from __future__ import annotations

import json

import pytest

from sibyl.supervisor.state import (
    Intervention,
    PendingRefit,
    SupervisorState,
)


class TestSupervisorState:
    def test_roundtrip(self, tmp_path):
        """State survives save → load cycle."""
        path = tmp_path / "state.json"
        state = SupervisorState()
        state.add_pending_refit(
            PendingRefit(
                domain="crypto",
                reason="low accuracy",
                confidence=0.8,
                accuracy_posterior=0.48,
                n_observations=50,
                queued_at="2026-03-08T00:00:00+00:00",
            )
        )
        state.record_intervention(
            Intervention(
                timestamp="2026-03-08T00:00:00+00:00",
                domain="crypto",
                trigger="refit_accuracy",
                action="retrain",
            )
        )
        state.set_cooldown("nfl", "2099-01-01T00:00:00+00:00")
        state.last_watch_cycle = "2026-03-08T00:00:00+00:00"
        state.save(path)

        loaded = SupervisorState.load(path)
        assert len(loaded.pending_refits) == 1
        assert loaded.pending_refits[0].domain == "crypto"
        assert len(loaded.interventions) == 1
        assert loaded.interventions[0].trigger == "refit_accuracy"
        assert loaded.is_cooldown_active("nfl")
        assert loaded.last_watch_cycle == "2026-03-08T00:00:00+00:00"

    def test_load_missing_file(self, tmp_path):
        """Loading from nonexistent path returns empty state."""
        state = SupervisorState.load(tmp_path / "nonexistent.json")
        assert state.pending_refits == []
        assert state.interventions == []

    def test_load_corrupt_file(self, tmp_path):
        """Loading corrupt JSON returns empty state."""
        path = tmp_path / "corrupt.json"
        path.write_text("{invalid json")
        state = SupervisorState.load(path)
        assert state.pending_refits == []

    def test_dedup_pending_refits(self):
        """Adding duplicate domain refit is ignored."""
        state = SupervisorState()
        refit = PendingRefit(
            domain="crypto",
            reason="low acc",
            confidence=0.8,
            accuracy_posterior=0.48,
            n_observations=50,
            queued_at="2026-03-08T00:00:00+00:00",
        )
        state.add_pending_refit(refit)
        state.add_pending_refit(refit)
        assert len(state.pending_refits) == 1

    def test_pop_highest_confidence(self):
        """Pop returns highest-confidence refit."""
        state = SupervisorState()
        state.add_pending_refit(
            PendingRefit(
                domain="nfl",
                reason="r1",
                confidence=0.3,
                accuracy_posterior=0.5,
                n_observations=40,
                queued_at="2026-03-08T00:00:00+00:00",
            )
        )
        state.add_pending_refit(
            PendingRefit(
                domain="crypto",
                reason="r2",
                confidence=0.9,
                accuracy_posterior=0.45,
                n_observations=60,
                queued_at="2026-03-08T00:00:00+00:00",
            )
        )

        best = state.pop_highest_confidence_refit()
        assert best is not None
        assert best.domain == "crypto"
        assert len(state.pending_refits) == 1

    def test_pop_empty(self):
        """Pop from empty queue returns None."""
        state = SupervisorState()
        assert state.pop_highest_confidence_refit() is None

    def test_cooldown_expired(self):
        """Expired cooldown returns False."""
        state = SupervisorState()
        state.set_cooldown("crypto", "2020-01-01T00:00:00+00:00")
        assert not state.is_cooldown_active("crypto")

    def test_cooldown_active(self):
        """Future cooldown returns True."""
        state = SupervisorState()
        state.set_cooldown("crypto", "2099-01-01T00:00:00+00:00")
        assert state.is_cooldown_active("crypto")

    def test_cooldown_no_entry(self):
        """Domain with no cooldown returns False."""
        state = SupervisorState()
        assert not state.is_cooldown_active("unknown")

    def test_intervention_trimming(self):
        """Interventions trimmed to last 100."""
        state = SupervisorState()
        for i in range(110):
            state.record_intervention(
                Intervention(
                    timestamp=f"2026-03-{i:03d}",
                    domain="test",
                    trigger="test",
                    action="test",
                )
            )
        assert len(state.interventions) == 100

    def test_refit_history_trimming(self):
        """Refit history trimmed to last 50."""
        state = SupervisorState()
        for i in range(60):
            state.record_refit_completion({"domain": "test", "i": i})
        assert len(state.refit_history) == 50

    def test_atomic_save(self, tmp_path):
        """Save uses tmp file + rename for atomicity."""
        path = tmp_path / "state.json"
        state = SupervisorState()
        state.save(path)
        assert path.exists()
        # Verify valid JSON
        data = json.loads(path.read_text())
        assert "pending_refits" in data
