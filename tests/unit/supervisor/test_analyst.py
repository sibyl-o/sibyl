"""Tests for SupervisorAnalyst."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from sibyl.supervisor.analyst import SupervisorAnalyst, _build_state_summary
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
