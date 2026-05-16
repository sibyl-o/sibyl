"""Tests for sibyl.auditing.checks.routines (Phase B #6 + #7 + #9)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from sibyl.auditing.checks.routines import (
    _ANTHROPIC_DAILY_CAP,
    _count_cron_invocations,
    _inventory_routine_numbers,
    check_routine_20_slot,
    check_routine_llm_budget,
)

# ── _inventory_routine_numbers ─────────────────────────────────────


def test_inventory_returns_empty_when_dir_missing(tmp_path: Path) -> None:
    assert _inventory_routine_numbers(tmp_path / "nope") == []


def test_inventory_extracts_two_digit_prefixes(tmp_path: Path) -> None:
    (tmp_path / "01-foo.sh").touch()
    (tmp_path / "02-bar.sh").touch()
    (tmp_path / "05-baz.sh").touch()
    (tmp_path / "_lib_helpers.sh").touch()  # non-numbered, skipped
    assert _inventory_routine_numbers(tmp_path) == [1, 2, 5]


def test_inventory_skips_subdirs_archive(tmp_path: Path) -> None:
    (tmp_path / "01-foo.sh").touch()
    (tmp_path / "_archive").mkdir()
    (tmp_path / "_archive" / "old.sh").touch()
    assert _inventory_routine_numbers(tmp_path) == [1]


# ── check_routine_20_slot ──────────────────────────────────────────


def test_slot_20_info_when_dir_absent(tmp_path: Path) -> None:
    with patch("sibyl.auditing.checks.routines._ROUTINES_DIR", tmp_path / "nope"):
        f = check_routine_20_slot()
    assert f.ok is True
    assert f.severity == "info"
    assert "off-host" in f.summary


def test_slot_20_info_when_20_absent(tmp_path: Path) -> None:
    (tmp_path / "19-x.sh").touch()
    (tmp_path / "21-y.sh").touch()
    with patch("sibyl.auditing.checks.routines._ROUTINES_DIR", tmp_path):
        f = check_routine_20_slot()
    assert f.ok is True
    assert "absent as expected" in f.summary
    assert 20 not in f.detail["routine_numbers"]


def test_slot_20_warn_when_20_reappears(tmp_path: Path) -> None:
    (tmp_path / "20-new-routine.sh").touch()
    with patch("sibyl.auditing.checks.routines._ROUTINES_DIR", tmp_path):
        f = check_routine_20_slot()
    assert f.ok is False
    assert f.severity == "warn"
    assert "reappeared" in f.summary


# ── _count_cron_invocations ────────────────────────────────────────


def test_count_cron_skips_comments_and_env() -> None:
    text = """
# Comment line
PATH=/usr/bin
SHELL=/bin/bash
MAILTO=""

0 11 * * 1-6  set -a; /home/sibyl/sibyl/deploy/claude-routines/01-x.sh
30 13 * * 2   /home/sibyl/sibyl/deploy/claude-routines/02-y.sh
"""
    assert _count_cron_invocations(text) == 2


def test_count_cron_handles_empty_input() -> None:
    assert _count_cron_invocations("") == 0


def test_count_cron_skips_non_routine_lines() -> None:
    text = """
0 0 * * * /usr/bin/something-else
0 0 * * * /home/sibyl/sibyl/deploy/claude-routines/01-x.sh
"""
    assert _count_cron_invocations(text) == 1


# ── check_routine_llm_budget ───────────────────────────────────────


def test_llm_budget_info_when_crontab_missing(tmp_path: Path) -> None:
    with patch("sibyl.auditing.checks.routines._ROUTINES_DIR", tmp_path / "nope"):
        f = check_routine_llm_budget()
    assert f.ok is True
    assert "off-host" in f.summary


def test_llm_budget_info_when_under_cap(tmp_path: Path) -> None:
    routines_dir = tmp_path / "r"
    routines_dir.mkdir()
    (routines_dir / "crontab.txt").write_text(
        "0 0 * * * /home/sibyl/sibyl/deploy/claude-routines/01-x.sh\n"
        "0 1 * * * /home/sibyl/sibyl/deploy/claude-routines/02-y.sh\n"
    )
    with patch("sibyl.auditing.checks.routines._ROUTINES_DIR", routines_dir):
        f = check_routine_llm_budget()
    assert f.ok is True
    assert f.detail["cron_invocations"] == 2


def test_llm_budget_warn_when_over_cap(tmp_path: Path) -> None:
    routines_dir = tmp_path / "r"
    routines_dir.mkdir()
    lines = [
        f"0 {i} * * * /home/sibyl/sibyl/deploy/claude-routines/{i:02d}-x.sh"
        for i in range(_ANTHROPIC_DAILY_CAP + 5)
    ]
    (routines_dir / "crontab.txt").write_text("\n".join(lines) + "\n")
    with patch("sibyl.auditing.checks.routines._ROUTINES_DIR", routines_dir):
        f = check_routine_llm_budget()
    assert f.ok is False
    assert f.severity == "warn"
    assert f.detail["cron_invocations"] > _ANTHROPIC_DAILY_CAP


# ── Live-repo regression ───────────────────────────────────────────


def test_live_slot_20_check_runs() -> None:
    """The real check against the live repo must not crash."""
    f = check_routine_20_slot()
    assert f.ok is True
    # Slot 20 should be absent in the live tree (per audit §10 CR2)
    assert "absent as expected" in f.summary or "off-host" in f.summary


def test_live_llm_budget_check_runs() -> None:
    """Smoke against live crontab.txt."""
    f = check_routine_llm_budget()
    assert "cron_invocations" in f.detail or "off-host" in f.summary
