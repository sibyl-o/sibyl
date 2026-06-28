"""Tests for the playbook synthesizer's pure functions + inject path."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "playbook_synthesis.py"


@pytest.fixture(scope="module")
def syn():
    spec = importlib.util.spec_from_file_location("playbook_synthesis", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestNormalizeSignature:
    def test_strips_trailing_date(self, syn) -> None:
        assert (
            syn._normalize_signature("settlement_loss:KXBTC:2026-05-28") == "settlement_loss:kxbtc"
        )

    def test_lowercases_and_collapses_ws(self, syn) -> None:
        assert syn._normalize_signature("  Daily   Loss ") == "daily loss"


class TestGroupBySignature:
    def test_groups_by_kind_and_signature(self, syn) -> None:
        groups = syn._group_by_signature(
            [
                {"trigger_kind": "kill_switch", "signature": "daily_loss"},
                {"trigger_kind": "kill_switch", "signature": "daily_loss"},
                {"trigger_kind": "kill_switch", "signature": "drawdown"},
            ]
        )
        assert groups[("kill_switch", "daily_loss")].__len__() == 2
        assert groups[("kill_switch", "drawdown")].__len__() == 1


class TestParsePlaybook:
    def test_valid(self, syn) -> None:
        raw = json.dumps(
            {
                "signature": "daily_loss",
                "trigger_kind": "kill_switch",
                "title": "Fix",
                "steps": [{"phase": "diagnose", "text": "x"}],
            }
        )
        assert syn._parse_playbook(raw)["title"] == "Fix"

    def test_strips_code_fences(self, syn) -> None:
        raw = '```json\n{"signature":"s","trigger_kind":"trade","title":"t","steps":[{"phase":"fix","text":"x"}]}\n```'
        assert syn._parse_playbook(raw) is not None

    def test_skip_sentinel_returns_none(self, syn) -> None:
        assert syn._parse_playbook('{"skip": true}') is None

    def test_missing_keys_returns_none(self, syn) -> None:
        assert syn._parse_playbook('{"signature": "s"}') is None

    def test_bad_phase_returns_none(self, syn) -> None:
        raw = json.dumps(
            {"signature": "s", "trigger_kind": "k", "title": "t", "steps": [{"phase": "nope"}]}
        )
        assert syn._parse_playbook(raw) is None

    def test_empty_steps_returns_none(self, syn) -> None:
        raw = json.dumps({"signature": "s", "trigger_kind": "k", "title": "t", "steps": []})
        assert syn._parse_playbook(raw) is None


class TestSkillMd:
    def test_renders_phase_sections(self, syn) -> None:
        md = syn._skill_md(
            {
                "signature": "daily_loss",
                "trigger_kind": "kill_switch",
                "title": "Fix daily loss",
                "domain": None,
                "steps": [
                    {"phase": "diagnose", "text": "check pnl"},
                    {"phase": "fix", "text": "widen window"},
                ],
            }
        )
        assert "name: playbook-daily-loss" in md
        assert "### Diagnose" in md
        assert "### Fix" in md
        assert "check pnl" in md


class TestExportSkillsQuarantine:
    """ADR-021 Phase 0: SKILL.md export is a no-op unless its flag is set."""

    def test_export_noop_without_flag(self, syn, monkeypatch) -> None:
        monkeypatch.delenv("SIBYL_PLAYBOOK_EXPORT_SKILLS", raising=False)
        from unittest.mock import patch

        class _FakeStore:
            def list_active(self, limit=500):  # would surface high-score rows
                raise AssertionError("store must not be consulted while quarantined")

        # No flag → returns [] before ever touching the store.
        with patch("sibyl.learning.playbook_store.PlaybookStore", return_value=_FakeStore()):
            assert syn.export_skills(dry_run=True) == []

    def test_export_runs_when_flag_set(self, syn, monkeypatch) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        monkeypatch.setenv("SIBYL_PLAYBOOK_EXPORT_SKILLS", "1")
        high = SimpleNamespace(success_score=0.9, signature="daily_loss")
        low = SimpleNamespace(success_score=0.1, signature="ignored")

        class _FakeStore:
            def list_active(self, limit=500):
                return [high, low]

        with patch("sibyl.learning.playbook_store.PlaybookStore", return_value=_FakeStore()):
            out = syn.export_skills(dry_run=True)
        # Only the >= SKILL_EXPORT_MIN_SCORE row is exported.
        assert out == ["daily-loss"]


class TestInjectPath:
    def test_dry_run_inject_writes_nothing(self, syn, tmp_path, capsys) -> None:
        spec = [
            {
                "signature": "daily_loss",
                "trigger_kind": "kill_switch",
                "title": "Fix",
                "steps": [{"phase": "diagnose", "text": "x"}],
            }
        ]
        p = tmp_path / "pb.json"
        p.write_text(json.dumps(spec))
        rc = syn._run_inject(str(p), dry_run=True)
        assert rc == 0
        out = capsys.readouterr().out
        assert '"injected": 1' in out

    def test_inject_skips_invalid_spec(self, syn, tmp_path, capsys) -> None:
        p = tmp_path / "bad.json"
        p.write_text(json.dumps([{"signature": "s"}]))  # missing keys
        rc = syn._run_inject(str(p), dry_run=True)
        assert rc == 0
        assert '"injected": 0' in capsys.readouterr().out

    def test_inject_recomputes_scores_when_writing(self, syn, tmp_path) -> None:
        spec = [
            {
                "signature": "daily_loss",
                "trigger_kind": "kill_switch",
                "title": "Fix",
                "steps": [{"phase": "diagnose", "text": "x"}],
            }
        ]
        p = tmp_path / "pb.json"
        p.write_text(json.dumps(spec))

        class _FakeStore:
            def recompute_scores(self):
                return {"rescored": 1, "deprecated": 0}

        from unittest.mock import patch

        with (
            patch.object(syn, "_persist_playbook", return_value=7),
            patch(
                "sibyl.learning.playbook_store.PlaybookStore", return_value=_FakeStore()
            ) as mock_cls,
        ):
            rc = syn._run_inject(str(p), dry_run=False)
        assert rc == 0
        mock_cls.assert_called_once()
