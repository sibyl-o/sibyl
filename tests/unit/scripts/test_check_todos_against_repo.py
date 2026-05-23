"""Tests for scripts/check_todos_against_repo.py."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_todos_against_repo.py"
_SPEC = importlib.util.spec_from_file_location("check_todos_against_repo", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
sys.modules["check_todos_against_repo"] = _MOD
_SPEC.loader.exec_module(_MOD)


def _todos_with(*lines: str) -> str:
    return "# TODOS\n\n" + "\n".join(lines) + "\n"


class TestExtractOpenBullets:
    def test_open_bullet_with_pr_ref_extracted(self):
        text = _todos_with("- [ ] AU-1 — fix via PR #310")
        bullets = _MOD._extract_open_bullets(text)
        assert len(bullets) == 1
        assert bullets[0].pr_refs == [310]
        assert "AU-1" in bullets[0].body

    def test_closed_bullet_skipped(self):
        text = _todos_with("- [x] Already done via PR #310")
        assert _MOD._extract_open_bullets(text) == []

    def test_open_bullet_without_pr_ref_skipped(self):
        text = _todos_with("- [ ] Some operator decision pending")
        assert _MOD._extract_open_bullets(text) == []

    def test_multiple_pr_refs_deduplicated(self):
        text = _todos_with("- [ ] Combined via PR #310 + PR #313 + #310")
        bullets = _MOD._extract_open_bullets(text)
        assert bullets[0].pr_refs == [310, 313]

    def test_line_numbers_are_1_based(self):
        text = "# Header\n\n- [ ] open via PR #100\n- [x] closed via PR #200\n"
        bullets = _MOD._extract_open_bullets(text)
        assert bullets[0].line_no == 3


class TestCheck:
    def test_no_findings_when_all_prs_open(self, tmp_path):
        todos = tmp_path / "TODOS.md"
        todos.write_text("- [ ] open via PR #100\n")
        with patch.object(_MOD, "_gh_pr_state", return_value="OPEN"):
            findings = _MOD.check(todos)
        assert findings == []

    def test_strong_finding_when_all_prs_merged(self, tmp_path):
        todos = tmp_path / "TODOS.md"
        todos.write_text("- [ ] stale via PR #310 + PR #313\n")
        with patch.object(_MOD, "_gh_pr_state", return_value="MERGED"):
            findings = _MOD.check(todos)
        assert len(findings) == 1
        assert findings[0].all_merged
        assert findings[0].merged_prs == [310, 313]

    def test_weak_finding_when_mixed(self, tmp_path):
        todos = tmp_path / "TODOS.md"
        todos.write_text("- [ ] partial via #310 + #999\n")
        states = {310: "MERGED", 999: "OPEN"}
        with patch.object(_MOD, "_gh_pr_state", side_effect=lambda n: states.get(n)):
            findings = _MOD.check(todos)
        assert len(findings) == 1
        assert findings[0].merged_prs == [310]
        assert findings[0].open_prs == [999]
        assert not findings[0].all_merged

    def test_unknown_state_is_weak(self, tmp_path):
        """gh CLI failure → unknown; bullet doesn't flag as strong stale."""
        todos = tmp_path / "TODOS.md"
        todos.write_text("- [ ] cannot-verify via #310 + #999\n")
        states = {310: "MERGED", 999: None}
        with patch.object(_MOD, "_gh_pr_state", side_effect=lambda n: states.get(n)):
            findings = _MOD.check(todos)
        assert findings[0].unknown_prs == [999]
        assert not findings[0].all_merged

    def test_missing_todos_returns_empty(self, tmp_path):
        assert _MOD.check(tmp_path / "no-such-file.md") == []


class TestFormatHuman:
    def test_no_findings(self):
        assert "No candidate-stale" in _MOD._format_human([])

    def test_findings_grouped_by_strength(self):
        from check_todos_against_repo import Bullet, Finding

        strong = Finding(
            bullet=Bullet(line_no=10, body="A via PR #1", pr_refs=[1]),
            merged_prs=[1],
            open_prs=[],
            unknown_prs=[],
        )
        weak = Finding(
            bullet=Bullet(line_no=20, body="B via PR #2 #3", pr_refs=[2, 3]),
            merged_prs=[2],
            open_prs=[3],
            unknown_prs=[],
        )
        out = _MOD._format_human([strong, weak])
        assert "STRONG" in out
        assert "WEAK" in out
        assert "TODOS.md:10" in out
        assert "TODOS.md:20" in out
