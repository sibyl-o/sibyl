"""Tests for SupervisorAnalyst."""

from __future__ import annotations

import json
import time
from unittest.mock import MagicMock, patch

import pytest

from sibyl.supervisor.analyst import (
    SupervisorAnalyst,
    _build_state_summary,
    _run_with_timeout,
)
from sibyl.supervisor.config import SupervisorConfig
from sibyl.supervisor.state import PendingRefit, SupervisorState


class TestBuildStateSummary:
    def test_includes_paper_states(self, tmp_path):
        state = SupervisorState()
        # Write a paper state
        (tmp_path / "paper_economics_state.json").write_text(
            json.dumps(
                {
                    "initial_equity_cents": 100_000,
                    "cash_cents": 105_000,
                    "unrealized_pnl_cents": 0,
                    "trade_count": 20,
                    "winning_trades": 12,
                }
            )
        )
        summary = _build_state_summary(state, tmp_path)
        assert "paper_economics_state" in summary
        assert "105" in summary or "$1050" in summary

    def test_reads_deployed_weather_checkpoint_with_open_position(self, tmp_path):
        from sibyl.markets.base import Side
        from sibyl.monitoring.pnl_tracker import PnLTracker

        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KXHIGHCHI-26SEP16-B75.5", Side.YES, 50, 600)
        tracker.save_checkpoint(tmp_path / "paper_state_weather_v2.json")

        summary = _build_state_summary(SupervisorState(), tmp_path)

        assert "paper_state_weather_v2: equity=$1000 return=+0.00%" in summary

    @pytest.mark.parametrize(
        "filename",
        [
            "paper_weather_ensemble_state.json",
            "paper_futures_state.json",
            "paper_futures_commodity_state.json",
        ],
    )
    def test_preserves_reporting_for_books_outside_watcher_actions(self, tmp_path, filename):
        from sibyl.monitoring.pnl_tracker import PnLTracker

        PnLTracker(initial_equity_cents=100_000).save_checkpoint(tmp_path / filename)

        summary = _build_state_summary(SupervisorState(), tmp_path)

        assert filename.removesuffix(".json") in summary

    def test_includes_pending_refits(self, tmp_path):
        state = SupervisorState()
        state.add_pending_refit(
            PendingRefit(
                domain="crypto",
                reason="low acc",
                confidence=0.8,
                accuracy_posterior=0.48,
                n_observations=50,
                queued_at="2026-03-08T00:00:00+00:00",
            )
        )
        summary = _build_state_summary(state, tmp_path)
        assert "crypto" in summary
        assert "low acc" in summary

    def test_truncation(self, tmp_path):
        """Summary is truncated to 1500 chars."""
        state = SupervisorState()
        summary = _build_state_summary(state, tmp_path)
        assert len(summary) <= 1500

    def test_includes_lessons_when_available(self, tmp_path):
        """P2-1: synthesizer + anomaly + auto-promotion lessons surface
        in the diagnostic prompt context (caps balance prompt budget)."""
        from datetime import UTC, datetime
        from unittest.mock import MagicMock

        state = SupervisorState()

        # Build fake lessons mirroring the real Lesson dataclass shape
        def _lesson(kind, summary, domain="equities"):
            lesson = MagicMock()
            lesson.kind = kind
            lesson.summary = summary
            lesson.domain = domain
            lesson.created_at = datetime.now(UTC)
            return lesson

        synth_lessons = [_lesson("synthesis", "weekly: top theme = vol regime shift")]
        anomaly_lessons = [
            _lesson("anomaly", "settlement_loss: AAPL -$50 prediction off"),
            _lesson("anomaly", "drift: feature x PSI=0.4", domain="crypto"),
        ]
        promote_lessons = [_lesson("auto_promotion", "promoted equities_v8 to shadow_production")]

        fake_store = MagicMock()

        def _list_recent(*, days, kinds, limit, **kwargs):
            kind = kinds[0]
            if kind == "synthesis":
                return synth_lessons
            if kind == "anomaly":
                return anomaly_lessons
            if kind == "auto_promotion":
                return promote_lessons
            return []

        fake_store.list_recent.side_effect = _list_recent

        with patch("sibyl.learning.lessons.LessonsStore", return_value=fake_store):
            summary = _build_state_summary(state, tmp_path)

        assert "Recent lessons" in summary
        assert "synthesis: weekly: top theme" in summary
        assert "anomaly[equities]: settlement_loss" in summary
        assert "anomaly[crypto]: drift" in summary
        assert "auto-promote[equities]: promoted equities_v8" in summary

    def test_lessons_failure_does_not_crash_summary(self, tmp_path):
        """LessonsStore outage must not break the digest."""
        state = SupervisorState()
        with patch(
            "sibyl.learning.lessons.LessonsStore",
            side_effect=RuntimeError("PG down"),
        ):
            # Should not raise
            summary = _build_state_summary(state, tmp_path)
        assert isinstance(summary, str)

    def test_lessons_hang_does_not_block_summary(self, tmp_path, caplog):
        """A wedged lessons DB (SELECT stuck on a table lock, no
        statement_timeout) must NOT hang the digest past its systemd start
        timeout — it degrades to a digest without lessons (OPS #1354).

        The pre-fix bare-except caught an *outage* but not a *hang*: this is
        the regression guard for the wall-clock bound.
        """
        state = SupervisorState()
        fake_store = MagicMock()

        def _slow_list_recent(*, days, kinds, limit, **kwargs):
            time.sleep(5.0)  # simulate a SELECT blocked on ACCESS EXCLUSIVE
            return []

        fake_store.list_recent.side_effect = _slow_list_recent

        with (
            patch("sibyl.learning.lessons.LessonsStore", return_value=fake_store),
            patch("sibyl.supervisor.analyst._LESSONS_ENRICHMENT_TIMEOUT_S", 0.05),
            caplog.at_level("WARNING"),
        ):
            started = time.monotonic()
            summary = _build_state_summary(state, tmp_path)
            elapsed = time.monotonic() - started

        # Returned promptly (bounded), well before the fake's 5s sleep.
        assert elapsed < 2.0
        assert isinstance(summary, str)
        assert "Recent lessons" not in summary
        assert "lessons enrichment exceeded" in caplog.text


class TestRunWithTimeout:
    def test_returns_value(self):
        assert _run_with_timeout(lambda: 42, 1.0) == 42

    def test_raises_timeout_on_slow_call(self):
        with pytest.raises(TimeoutError):
            _run_with_timeout(lambda: time.sleep(5.0), 0.05)

    def test_propagates_exception(self):
        def boom():
            raise ValueError("kaboom")

        with pytest.raises(ValueError, match="kaboom"):
            _run_with_timeout(boom, 1.0)

    def test_non_positive_timeout_runs_inline(self):
        """timeout<=0 disables the bound (runs in-thread, no watchdog)."""
        assert _run_with_timeout(lambda: "ok", 0) == "ok"


class TestSupervisorAnalyst:
    def test_heuristic_fallback(self, tmp_path):
        """Without Claude, produces heuristic digest."""
        state_path = tmp_path / "state.json"
        state = SupervisorState()
        state.add_pending_refit(
            PendingRefit(
                domain="crypto",
                reason="low acc",
                confidence=0.8,
                accuracy_posterior=0.48,
                n_observations=50,
                queued_at="2026-03-08T00:00:00+00:00",
            )
        )
        state.save(state_path)

        config = SupervisorConfig(state_path=str(state_path))

        # Ensure no anthropic key
        with patch.dict("os.environ", {}, clear=True):
            analyst = SupervisorAnalyst(
                config=config,
                data_dir=str(tmp_path),
            )
            # Force heuristic path
            analyst._use_llm = False
            digest = analyst.generate_digest()

        assert not digest["used_llm"]
        assert len(digest["diagnosis"]) == 1
        assert digest["diagnosis"][0]["domain"] == "crypto"

    def test_digest_saved_to_file(self, tmp_path):
        """Digest is saved to data/supervisor_digest.json."""
        state_path = tmp_path / "state.json"
        log_path = tmp_path / "log.jsonl"
        SupervisorState().save(state_path)

        config = SupervisorConfig(
            state_path=str(state_path),
            log_path=str(log_path),
        )
        analyst = SupervisorAnalyst(
            config=config,
            data_dir=str(tmp_path),
        )
        analyst._use_llm = False
        analyst.generate_digest()

        digest_path = tmp_path / "supervisor_digest.json"
        assert digest_path.exists()
        data = json.loads(digest_path.read_text())
        assert "generated_at" in data

    def test_digest_updates_state(self, tmp_path):
        """Digest updates last_analysis timestamp."""
        state_path = tmp_path / "state.json"
        log_path = tmp_path / "log.jsonl"
        SupervisorState().save(state_path)

        config = SupervisorConfig(
            state_path=str(state_path),
            log_path=str(log_path),
        )
        analyst = SupervisorAnalyst(
            config=config,
            data_dir=str(tmp_path),
        )
        analyst._use_llm = False
        analyst.generate_digest()

        state = SupervisorState.load(state_path)
        assert state.last_analysis != ""
