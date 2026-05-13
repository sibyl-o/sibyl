"""Tests for scripts/serena_plan_cleanup.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import date
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "serena_plan_cleanup.py"
_spec = importlib.util.spec_from_file_location("serena_plan_cleanup", _SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
spc = sys.modules.setdefault("serena_plan_cleanup", importlib.util.module_from_spec(_spec))
_spec.loader.exec_module(spc)


def _make_plan(plans_dir: Path, filename: str, content: str = "# Plan\n") -> Path:
    plans_dir.mkdir(parents=True, exist_ok=True)
    p = plans_dir / filename
    p.write_text(content)
    return p


class TestPlanDate:
    def test_valid_prefix_parsed(self):
        assert spc._plan_date("2026-01-15_thing.md") == date(2026, 1, 15)

    def test_no_prefix_returns_none(self):
        assert spc._plan_date("no-date-prefix.md") is None

    def test_invalid_date_returns_none(self):
        assert spc._plan_date("2026-13-45_bad.md") is None


class TestCollectCandidates:
    def test_excludes_index(self, tmp_path):
        _make_plan(tmp_path, "_index.md")
        _make_plan(tmp_path, "2024-01-01_old.md")
        candidates = spc.collect_candidates(tmp_path, age_days=90, today=date(2026, 5, 12))
        assert {p.name for p in candidates} == {"2024-01-01_old.md"}

    def test_keeps_recent(self, tmp_path):
        _make_plan(tmp_path, "2026-05-01_recent.md")
        _make_plan(tmp_path, "2024-01-01_old.md")
        candidates = spc.collect_candidates(tmp_path, age_days=90, today=date(2026, 5, 12))
        assert {p.name for p in candidates} == {"2024-01-01_old.md"}

    def test_files_without_date_prefix_skipped(self, tmp_path):
        _make_plan(tmp_path, "no-date.md")
        candidates = spc.collect_candidates(tmp_path, age_days=90, today=date(2026, 5, 12))
        assert candidates == []


class TestRun:
    def test_dry_run_makes_no_changes(self, tmp_path):
        old = _make_plan(tmp_path, "2024-01-01_old.md")
        summary = spc.run(plans_dir=tmp_path, execute=False, today=date(2026, 5, 12))
        assert summary["n_candidates"] == 1
        assert summary["n_archived"] == 0
        assert old.exists()

    def test_execute_moves_to_archive_by_year(self, tmp_path):
        old1 = _make_plan(tmp_path, "2024-01-01_jan.md")
        old2 = _make_plan(tmp_path, "2025-06-15_jun.md")
        summary = spc.run(plans_dir=tmp_path, execute=True, today=date(2026, 5, 12))
        assert summary["n_archived"] == 2
        assert not old1.exists()
        assert not old2.exists()
        assert (tmp_path / "_archive" / "2024" / "2024-01-01_jan.md").is_file()
        assert (tmp_path / "_archive" / "2025" / "2025-06-15_jun.md").is_file()

    def test_index_rewritten_to_drop_archived_lines(self, tmp_path):
        _make_plan(tmp_path, "2024-01-01_old.md")
        _make_plan(tmp_path, "2026-05-01_recent.md")
        _make_plan(
            tmp_path,
            "_index.md",
            "# Plan Index\n\n"
            "- 2024-01-01 — [old](2024-01-01_old.md) — old thing\n"
            "- 2026-05-01 — [recent](2026-05-01_recent.md) — recent thing\n",
        )
        spc.run(plans_dir=tmp_path, execute=True, today=date(2026, 5, 12))
        index = (tmp_path / "_index.md").read_text()
        assert "2024-01-01_old.md" not in index
        assert "2026-05-01_recent.md" in index  # not archived → kept

    def test_idempotent_second_run(self, tmp_path):
        _make_plan(tmp_path, "2024-01-01_old.md")
        spc.run(plans_dir=tmp_path, execute=True, today=date(2026, 5, 12))
        # Second pass: 0 candidates (old file has moved to _archive)
        s2 = spc.run(plans_dir=tmp_path, execute=True, today=date(2026, 5, 12))
        assert s2["n_candidates"] == 0


class TestMain:
    def test_main_emits_json(self, tmp_path, capsys):
        _make_plan(tmp_path, "2024-01-01_old.md")
        rc = spc.main(["--plans-dir", str(tmp_path)])
        assert rc == 0
        lines = capsys.readouterr().out.strip().splitlines()
        summary = json.loads(lines[-1])
        assert summary["n_candidates"] == 1
        assert summary["n_archived"] == 0  # dry-run
