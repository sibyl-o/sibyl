"""Tests for trade-playbook conditioning in LessonConditioner (Phase 4)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from sibyl.learning.conditioner import ConditioningContext, LessonConditioner

_PB = {"id": 7, "title": "Trim in high-vol", "steps": [{"text": "cut size 50%"}]}


class TestContextHelpers:
    def test_active_playbook_ids_property(self) -> None:
        ctx = ConditioningContext(is_conditioned=True, playbooks=[_PB, {"id": 8, "steps": []}])
        assert ctx.active_playbook_ids == [7, 8]

    def test_active_playbook_ids_skips_missing_id(self) -> None:
        ctx = ConditioningContext(is_conditioned=True, playbooks=[{"title": "x"}])
        assert ctx.active_playbook_ids == []

    def test_to_dict_includes_playbook_ids(self) -> None:
        ctx = ConditioningContext(is_conditioned=True, playbooks=[_PB])
        assert ctx.to_dict()["active_playbook_ids"] == [7]

    def test_format_playbooks_renders_steps(self) -> None:
        out = LessonConditioner._format_playbooks([_PB])
        assert "Trade playbooks" in out
        assert "Trim in high-vol" in out
        assert "cut size 50%" in out

    def test_trade_playbooks_no_regime_returns_empty(self) -> None:
        assert LessonConditioner._trade_playbooks(domain="crypto", regime=None) == []

    def test_trade_playbooks_fail_soft(self) -> None:
        with patch(
            "sibyl.learning.playbook_store.lookup_by_signature", side_effect=RuntimeError("x")
        ):
            assert LessonConditioner._trade_playbooks(domain="crypto", regime="high_vol") == []


class TestContextFor:
    def test_gate_off_no_playbooks(self) -> None:
        with patch("sibyl.learning.conditioner._enabled", return_value=False):
            ctx = LessonConditioner().context_for(
                domain="crypto", account="paper:crypto", contract_id="BTC", regime="high_vol"
            )
        assert ctx.is_conditioned is False
        assert ctx.playbooks == []

    def test_conditioned_appends_trade_playbooks(self) -> None:
        partitioner = MagicMock()
        partitioner.decide.return_value = MagicMock(is_conditioned=True, bucket="conditioned")
        with (
            patch("sibyl.learning.conditioner._enabled", return_value=True),
            patch("sibyl.learning.conditioner.relevant_to", return_value=[]),
            patch("sibyl.learning.conditioner.format_lessons_for_prompt", return_value="LESSONS"),
            patch("sibyl.learning.playbook_store.lookup_by_signature", return_value=[_PB]),
        ):
            ctx = LessonConditioner(partitioner=partitioner).context_for(
                domain="crypto", account="paper:crypto", contract_id="BTC", regime="high_vol"
            )
        assert ctx.is_conditioned is True
        assert ctx.active_playbook_ids == [7]
        assert "Trade playbooks" in ctx.lessons_text
        assert "LESSONS" in ctx.lessons_text
