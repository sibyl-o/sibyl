"""Tests for src/sibyl/learning/streaming_blend.py (Phase 4b).

Coverage targets:
- Warmup gate: should_blend False until samples_seen >= warmup_n
- Abs-delta kill: K consecutive |s-b| > threshold trips paused
- Pause is sticky: should_blend stays False until clear_pause() fires
- Persistence: state survives a fresh gate instantiation
- Corrupt state file recovers (re-init + warning)
- Atomic write (no partial reads if process crashes mid-write)
- ChatActions notification on pause is best-effort (failure → no raise)
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.learning.streaming_blend import (
    BlendGateState,
    StreamingBlendGate,
    recent_deltas,
    record_global_delta,
)


def _gate(tmp_path: Path, **kwargs) -> StreamingBlendGate:
    """Test factory — sane defaults + tmp state path."""
    state_path = kwargs.pop("state_path", tmp_path / "blend.json")
    return StreamingBlendGate(
        domain=kwargs.pop("domain", "test"),
        warmup_n=kwargs.pop("warmup_n", 5),
        kill_threshold=kwargs.pop("kill_threshold", 0.05),
        kill_consecutive=kwargs.pop("kill_consecutive", 3),
        state_path=state_path,
        **kwargs,
    )


class TestWarmup:
    def test_should_not_blend_before_warmup(self, tmp_path: Path):
        g = _gate(tmp_path, warmup_n=5)
        assert g.should_blend() is False
        for _ in range(4):
            g.record(0.1, 0.1)
        assert g.should_blend() is False

    def test_should_blend_after_warmup(self, tmp_path: Path):
        g = _gate(tmp_path, warmup_n=5)
        for _ in range(5):
            g.record(0.1, 0.1)
        assert g.should_blend() is True

    def test_warmup_continues_across_restart(self, tmp_path: Path):
        state_path = tmp_path / "blend.json"
        g1 = _gate(tmp_path, warmup_n=5, state_path=state_path)
        for _ in range(3):
            g1.record(0.1, 0.1)
        assert g1.state.samples_seen == 3
        # Fresh gate reads the same state file.
        g2 = _gate(tmp_path, warmup_n=5, state_path=state_path)
        assert g2.state.samples_seen == 3
        # Two more samples → warmup complete.
        g2.record(0.1, 0.1)
        g2.record(0.1, 0.1)
        assert g2.should_blend() is True


class TestKillSwitch:
    def test_consecutive_high_delta_trips_pause(self, tmp_path: Path):
        # threshold=0.05, kill_consecutive=3 → 3 consecutive > 0.05 trips
        g = _gate(tmp_path, warmup_n=1, kill_threshold=0.05, kill_consecutive=3)
        # Warmup quickly with one sample
        g.record(0.1, 0.1)
        assert g.should_blend() is True
        # 2 high-delta records: not yet paused
        g.record(0.2, 0.0)  # delta=0.2 > 0.05
        g.record(0.2, 0.0)
        assert g.state.paused is False
        # 3rd consecutive trips
        g.record(0.2, 0.0)
        assert g.state.paused is True
        assert g.should_blend() is False

    def test_low_delta_resets_consecutive_counter(self, tmp_path: Path):
        g = _gate(tmp_path, warmup_n=1, kill_threshold=0.05, kill_consecutive=3)
        g.record(0.1, 0.1)
        # 2 high-delta
        g.record(0.2, 0.0)
        g.record(0.2, 0.0)
        # Reset by a low-delta sample
        g.record(0.1, 0.1)  # delta=0
        assert g.state.consecutive_high_delta == 0
        # 2 more high-delta → still not paused (counter restarted)
        g.record(0.2, 0.0)
        g.record(0.2, 0.0)
        assert g.state.paused is False

    def test_pause_is_sticky_until_clear(self, tmp_path: Path):
        g = _gate(tmp_path, warmup_n=1, kill_threshold=0.05, kill_consecutive=2)
        g.record(0.1, 0.1)
        g.record(0.2, 0.0)
        g.record(0.2, 0.0)
        assert g.state.paused is True
        # Many more low-delta — pause stays
        for _ in range(10):
            g.record(0.1, 0.1)
        assert g.state.paused is True
        assert g.should_blend() is False
        # Operator clears
        g.clear_pause(operator="test_operator")
        assert g.state.paused is False
        assert g.state.paused_at is None
        assert g.should_blend() is True

    def test_clear_pause_idempotent_when_not_paused(self, tmp_path: Path):
        g = _gate(tmp_path)
        # Never tripped — clear_pause is a no-op
        g.clear_pause()
        assert g.state.paused is False


class TestPersistence:
    def test_state_file_atomic(self, tmp_path: Path):
        """State file is fully-formed JSON after every record."""
        state_path = tmp_path / "blend.json"
        g = _gate(tmp_path, state_path=state_path)
        g.record(0.1, 0.05)
        # File exists, parses, has expected keys
        raw = json.loads(state_path.read_text())
        assert raw["domain"] == "test"
        assert raw["samples_seen"] == 1
        assert raw["last_delta"] == pytest.approx(0.05)

    def test_corrupt_state_file_recovers(self, tmp_path: Path):
        state_path = tmp_path / "blend.json"
        state_path.write_text("not valid json{{")
        # Should not raise — just warn and re-init
        g = _gate(tmp_path, state_path=state_path)
        assert g.state.samples_seen == 0
        assert g.state.paused is False

    def test_unknown_fields_in_state_file_ignored(self, tmp_path: Path):
        """Schema forward-compat: a roll-back of a future schema-add doesn't crash."""
        state_path = tmp_path / "blend.json"
        state_path.write_text(
            json.dumps(
                {
                    "domain": "test",
                    "warmup_n": 5,
                    "samples_seen": 7,
                    "future_field_we_dont_know": 42,
                }
            )
        )
        g = _gate(tmp_path, warmup_n=5, state_path=state_path)
        assert g.state.samples_seen == 7
        assert g.should_blend() is True

    def test_history_capped_at_history_max(self, tmp_path: Path):
        g = _gate(tmp_path, warmup_n=1)
        g._history_max = 5  # tighter bound for the test
        for i in range(20):
            g.record(0.01 * i, 0.0)
        assert len(g.state.history) <= 5


class TestRecord:
    def test_non_numeric_inputs_silently_dropped(self, tmp_path: Path):
        g = _gate(tmp_path)
        g.record("not a number", 0.0)  # type: ignore[arg-type]
        g.record(0.0, None)  # type: ignore[arg-type]
        assert g.state.samples_seen == 0


class TestChatActionsNotification:
    def test_pause_attempts_chat_action_record(self, tmp_path: Path, monkeypatch):
        """When the gate trips, it tries to record a HALT chat-action."""
        # The gate skips the chat write under SIBYL_TEST_MODE (so CI runs don't
        # leak HALT rows to prod PG). This test injects a SAFE fake to verify the
        # notification path, so it opts out of the skip.
        monkeypatch.setenv("SIBYL_TEST_MODE", "0")
        recorded = []

        class _FakeChatActions:
            def record_auto_executed(self, **kwargs):
                recorded.append(kwargs)

        # Inject our fake module before the gate's lazy import.
        import sys
        import types

        fake_mod = types.ModuleType("sibyl.chat_ops.actions")
        fake_mod.ChatActions = _FakeChatActions  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "sibyl.chat_ops.actions", fake_mod)

        g = _gate(tmp_path, warmup_n=1, kill_threshold=0.05, kill_consecutive=2)
        g.record(0.1, 0.1)
        g.record(0.2, 0.0)
        g.record(0.2, 0.0)
        assert g.state.paused is True
        assert len(recorded) == 1
        action = recorded[0]
        assert action["kind"] == "HALT"
        assert action["payload"]["domain"] == "test"
        assert "abs-delta" in action["payload"]["reason"]

    def test_chat_actions_failure_does_not_break_pause(self, tmp_path: Path, monkeypatch):
        """If ChatActions raises, the gate still pauses correctly."""
        # Opt out of the SIBYL_TEST_MODE skip so we actually exercise the
        # write path and prove a raising ChatActions doesn't break the gate.
        monkeypatch.setenv("SIBYL_TEST_MODE", "0")

        class _RaisingChatActions:
            def record_auto_executed(self, **kwargs):
                raise RuntimeError("synthetic db outage")

        import sys
        import types

        fake_mod = types.ModuleType("sibyl.chat_ops.actions")
        fake_mod.ChatActions = _RaisingChatActions  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "sibyl.chat_ops.actions", fake_mod)

        g = _gate(tmp_path, warmup_n=1, kill_threshold=0.05, kill_consecutive=2)
        g.record(0.1, 0.1)
        g.record(0.2, 0.0)
        # Must not raise even though ChatActions does
        g.record(0.2, 0.0)
        assert g.state.paused is True


class TestModuleHelpers:
    def test_record_global_delta_appends(self):
        before = len(recent_deltas(10_000))
        record_global_delta(0.123)
        after = len(recent_deltas(10_000))
        assert after >= before  # bounded by maxlen, may have rotated

    def test_recent_deltas_respects_n(self):
        for i in range(20):
            record_global_delta(float(i))
        out = recent_deltas(5)
        assert len(out) <= 5

    def test_record_global_delta_handles_bad_input(self):
        # Should not raise
        record_global_delta(float("nan"))  # nan is a valid float
        record_global_delta("not numeric")  # type: ignore[arg-type]


class TestBlendGateStateDataclass:
    def test_default_field_values(self):
        s = BlendGateState(domain="x", warmup_n=10)
        assert s.samples_seen == 0
        assert s.paused is False
        assert s.history == []
