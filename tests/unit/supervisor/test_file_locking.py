"""Tests for supervisor file locking (locked_state context manager)."""

from __future__ import annotations

import fcntl
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from sibyl.supervisor.state import (
    STALE_RETRAINING_HOURS,
    PendingRefit,
    SupervisorState,
    _lock_path_for,
    locked_state,
)


class TestLockPathFor:
    def test_returns_lock_suffix(self, tmp_path):
        state_path = tmp_path / "supervisor_state.json"
        lock_path = _lock_path_for(state_path)
        assert lock_path == tmp_path / "supervisor_state.lock"

    def test_string_path(self, tmp_path):
        lock_path = _lock_path_for(str(tmp_path / "state.json"))
        assert lock_path == tmp_path / "state.lock"


class TestLockedState:
    def test_loads_and_saves(self, tmp_path):
        """Basic usage: load, mutate, save on exit."""
        state_path = tmp_path / "state.json"
        # Pre-populate
        state = SupervisorState()
        state.save(state_path)

        with locked_state(state_path) as s:
            s.last_watch_cycle = "2026-03-15T00:00:00+00:00"

        # Verify it was saved
        reloaded = SupervisorState.load(state_path)
        assert reloaded.last_watch_cycle == "2026-03-15T00:00:00+00:00"

    def test_creates_lock_file(self, tmp_path):
        """Lock file is created adjacent to state path."""
        state_path = tmp_path / "state.json"
        SupervisorState().save(state_path)

        with locked_state(state_path) as _:
            lock_path = _lock_path_for(state_path)
            assert lock_path.exists()

    def test_missing_state_creates_empty(self, tmp_path):
        """If state file doesn't exist, starts with empty state."""
        state_path = tmp_path / "nonexistent.json"

        with locked_state(state_path) as s:
            assert len(s.pending_refits) == 0
            s.last_analysis = "test"

        # State was saved
        reloaded = SupervisorState.load(state_path)
        assert reloaded.last_analysis == "test"

    def test_creates_parent_dirs(self, tmp_path):
        """Parent directories are created for the lock file."""
        state_path = tmp_path / "deep" / "nested" / "state.json"
        # locked_state should create parent dirs for the lock file
        with locked_state(state_path) as s:
            s.last_analysis = "deep"

        assert state_path.exists()

    def test_exclusive_lock_serializes_access(self, tmp_path):
        """Two threads using locked_state don't corrupt state."""
        state_path = tmp_path / "state.json"
        state = SupervisorState()
        state.save(state_path)

        results = []
        barrier = threading.Barrier(2)

        def increment(thread_id: int) -> None:
            barrier.wait()  # Ensure both start at the same time
            for _ in range(10):
                with locked_state(state_path) as s:
                    # Read-modify-write: increment trade count in refit_history
                    current = len(s.refit_history)
                    s.refit_history.append(
                        {"thread": thread_id, "seq": current}
                    )
            results.append(thread_id)

        t1 = threading.Thread(target=increment, args=(1,))
        t2 = threading.Thread(target=increment, args=(2,))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        # Both threads finished
        assert len(results) == 2

        # No entries lost — should have exactly 20
        final = SupervisorState.load(state_path)
        assert len(final.refit_history) == 20

        # Verify sequential ordering (each entry's seq matches its index)
        for i, entry in enumerate(final.refit_history):
            assert entry["seq"] == i

    def test_lock_released_on_exception(self, tmp_path):
        """Lock is released even if the body raises."""
        state_path = tmp_path / "state.json"
        SupervisorState().save(state_path)

        with pytest.raises(ValueError, match="boom"):
            with locked_state(state_path) as _:
                raise ValueError("boom")

        # Lock should be released — we can acquire it again
        with locked_state(state_path) as s:
            s.last_analysis = "after_error"

        reloaded = SupervisorState.load(state_path)
        assert reloaded.last_analysis == "after_error"

    def test_state_not_saved_on_exception(self, tmp_path):
        """If the body raises, state changes are NOT persisted."""
        state_path = tmp_path / "state.json"
        original = SupervisorState()
        original.last_analysis = "original"
        original.save(state_path)

        with pytest.raises(ValueError):
            with locked_state(state_path) as s:
                s.last_analysis = "mutated"
                raise ValueError("rollback")

        # Original value preserved (save was not called)
        reloaded = SupervisorState.load(state_path)
        assert reloaded.last_analysis == "original"


class TestStaleRetrainingExpiry:
    def _make_state_with_active_retraining(
        self,
        state_path: Path,
        started_at: str,
        pid: int = 99999,
    ) -> None:
        state = SupervisorState()
        state.active_retraining = {
            "domain": "crypto",
            "started_at": started_at,
            "pid": pid,
        }
        state.save(state_path)

    def test_no_expiry_by_default(self, tmp_path):
        """Without expire_stale_retraining, old locks are not cleared."""
        state_path = tmp_path / "state.json"
        old_time = (
            datetime.now(UTC) - timedelta(hours=STALE_RETRAINING_HOURS + 1)
        ).isoformat()
        self._make_state_with_active_retraining(state_path, old_time)

        with locked_state(state_path) as s:
            # Should NOT be cleared
            assert s.active_retraining is not None

    def test_expires_old_retraining(self, tmp_path):
        """Stale locks older than STALE_RETRAINING_HOURS are cleared."""
        state_path = tmp_path / "state.json"
        old_time = (
            datetime.now(UTC) - timedelta(hours=STALE_RETRAINING_HOURS + 1)
        ).isoformat()
        self._make_state_with_active_retraining(state_path, old_time)

        with locked_state(state_path, expire_stale_retraining=True) as s:
            assert s.active_retraining is None

    def test_preserves_fresh_retraining(self, tmp_path):
        """Recent active_retraining is NOT expired."""
        state_path = tmp_path / "state.json"
        recent_time = (
            datetime.now(UTC) - timedelta(hours=1)
        ).isoformat()
        self._make_state_with_active_retraining(state_path, recent_time)

        with locked_state(state_path, expire_stale_retraining=True) as s:
            assert s.active_retraining is not None
            assert s.active_retraining["domain"] == "crypto"

    def test_expires_unparseable_timestamp(self, tmp_path):
        """Bad started_at timestamp is treated as stale."""
        state_path = tmp_path / "state.json"
        self._make_state_with_active_retraining(
            state_path, "not-a-timestamp"
        )

        with locked_state(state_path, expire_stale_retraining=True) as s:
            assert s.active_retraining is None

    def test_expires_missing_started_at(self, tmp_path):
        """active_retraining without started_at is NOT auto-expired.

        The started_at key being absent means this is a legacy entry.
        Without expire_stale_retraining or a missing key, the old PID
        check in the retrainer handles it.
        """
        state_path = tmp_path / "state.json"
        state = SupervisorState()
        state.active_retraining = {"domain": "crypto", "pid": 99999}
        state.save(state_path)

        with locked_state(state_path, expire_stale_retraining=True) as s:
            # No started_at → not expired by timestamp logic
            assert s.active_retraining is not None

    def test_just_under_threshold(self, tmp_path):
        """Retraining just under the threshold is NOT expired."""
        state_path = tmp_path / "state.json"
        # 1 minute under the threshold — comfortably fresh
        under_time = (
            datetime.now(UTC) - timedelta(hours=STALE_RETRAINING_HOURS) + timedelta(minutes=1)
        ).isoformat()
        self._make_state_with_active_retraining(state_path, under_time)

        with locked_state(state_path, expire_stale_retraining=True) as s:
            assert s.active_retraining is not None

    def test_stale_retraining_hours_constant(self):
        """Verify the constant has the expected value."""
        assert STALE_RETRAINING_HOURS == 6


class TestLockedStateIntegration:
    """Integration tests verifying locking works with watcher/retrainer/analyst patterns."""

    def test_watcher_pattern(self, tmp_path):
        """Watcher pattern: read state, add refits, save."""
        state_path = tmp_path / "state.json"
        SupervisorState().save(state_path)

        with locked_state(state_path) as state:
            state.add_pending_refit(
                PendingRefit(
                    domain="crypto",
                    reason="test",
                    confidence=0.9,
                    accuracy_posterior=0.45,
                    n_observations=50,
                    queued_at=datetime.now(UTC).isoformat(),
                )
            )
            state.last_watch_cycle = datetime.now(UTC).isoformat()

        reloaded = SupervisorState.load(state_path)
        assert len(reloaded.pending_refits) == 1
        assert reloaded.pending_refits[0].domain == "crypto"

    def test_retrainer_pop_pattern(self, tmp_path):
        """Retrainer pattern: pop refit, set active, save."""
        state_path = tmp_path / "state.json"
        state = SupervisorState()
        state.add_pending_refit(
            PendingRefit(
                domain="crypto",
                reason="test",
                confidence=0.9,
                accuracy_posterior=0.45,
                n_observations=50,
                queued_at=datetime.now(UTC).isoformat(),
            )
        )
        state.save(state_path)

        with locked_state(state_path, expire_stale_retraining=True) as s:
            refit = s.pop_highest_confidence_refit()
            assert refit is not None
            s.active_retraining = {
                "domain": refit.domain,
                "started_at": datetime.now(UTC).isoformat(),
            }

        reloaded = SupervisorState.load(state_path)
        assert len(reloaded.pending_refits) == 0
        assert reloaded.active_retraining is not None
        assert reloaded.active_retraining["domain"] == "crypto"

    def test_analyst_read_then_write_pattern(self, tmp_path):
        """Analyst pattern: read state in one lock, write in another."""
        state_path = tmp_path / "state.json"
        state = SupervisorState()
        state.add_pending_refit(
            PendingRefit(
                domain="nfl",
                reason="test",
                confidence=0.5,
                accuracy_posterior=0.5,
                n_observations=30,
                queued_at=datetime.now(UTC).isoformat(),
            )
        )
        state.save(state_path)

        # Phase 1: read
        with locked_state(state_path) as s:
            n_refits = len(s.pending_refits)

        assert n_refits == 1

        # Phase 2: write (re-lock)
        with locked_state(state_path) as s:
            s.last_analysis = datetime.now(UTC).isoformat()

        reloaded = SupervisorState.load(state_path)
        assert reloaded.last_analysis != ""
        # Refit still there (we didn't pop it)
        assert len(reloaded.pending_refits) == 1

    def test_concurrent_watcher_and_retrainer(self, tmp_path):
        """Simulate watcher and retrainer accessing state concurrently."""
        state_path = tmp_path / "state.json"
        state = SupervisorState()
        state.add_pending_refit(
            PendingRefit(
                domain="crypto",
                reason="drift",
                confidence=0.9,
                accuracy_posterior=0.45,
                n_observations=60,
                queued_at=datetime.now(UTC).isoformat(),
            )
        )
        state.save(state_path)

        errors: list[str] = []
        barrier = threading.Barrier(2)

        def watcher_cycle() -> None:
            try:
                barrier.wait()
                with locked_state(state_path) as s:
                    # Simulate watcher adding a new refit
                    s.add_pending_refit(
                        PendingRefit(
                            domain="nfl",
                            reason="watcher-added",
                            confidence=0.5,
                            accuracy_posterior=0.5,
                            n_observations=30,
                            queued_at=datetime.now(UTC).isoformat(),
                        )
                    )
                    s.last_watch_cycle = datetime.now(UTC).isoformat()
            except Exception as e:
                errors.append(f"watcher: {e}")

        def retrainer_pop() -> None:
            try:
                barrier.wait()
                with locked_state(state_path, expire_stale_retraining=True) as s:
                    refit = s.pop_highest_confidence_refit()
                    if refit:
                        s.active_retraining = {
                            "domain": refit.domain,
                            "started_at": datetime.now(UTC).isoformat(),
                        }
            except Exception as e:
                errors.append(f"retrainer: {e}")

        t1 = threading.Thread(target=watcher_cycle)
        t2 = threading.Thread(target=retrainer_pop)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        assert not errors, f"Errors: {errors}"

        final = SupervisorState.load(state_path)
        # The crypto refit was popped by retrainer, nfl was added by watcher.
        # Due to serialization, one happens before the other.
        # Either way, state should be consistent (no corruption).
        assert isinstance(final.pending_refits, list)
        assert isinstance(final.refit_history, list)
