"""R4/weather's status is DERIVED from the R4 fixture registry (tau's ruling, 2026-09-30).

The registry is the two ``EXPECTED_XFAILS`` sets of the R4 files: each names a test that
strict-xfails because the settlement-rule branch it pins is not handled yet, and each such
test's xfail reason names its issue. So: FAIL naming those branches and issues while any
remain, PASS at zero, NOT INSTRUMENTED only if the registry is absent, and FAIL (never PASS)
when it cannot be read.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
UNIT = "tests/unit/r4/test_r4_weather_settlement_branches.py"
PG = "tests/integration/test_r4_weather_pg.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_r4", REPO / "scripts" / "check_r4.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


R4 = _load()


def _tree(tmp_path: Path, edit=None) -> Path:
    """A copy of the two registry files under ``tmp_path``, optionally edited."""
    for rel in (UNIT, PG):
        text = (REPO / rel).read_text()
        if edit is not None:
            text = edit(rel, text)
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text)
    return tmp_path


def _open(report) -> list[tuple[str, int]]:
    return [(b.branch, b.issue) for b in report.open]


def test_at_head_it_fails_naming_the_unhandled_branch():
    """Today's registry (B4 was fixed by #2395, B8 by #2396, B3 by #2393, B6 by #2394). This
    test is EXPECTED to change when a branch is fixed: the fix removes its xfail, and this
    list shrinks with it."""
    report = R4.read(REPO, ref=None)
    assert report.state == "FAIL", report
    assert _open(report) == [("B9", 2397)]
    assert report.problems == []


def test_the_row_names_each_branch_its_issue_and_its_test_count():
    state, detail = R4.row(R4.read(REPO, ref=None))
    assert state == "FAIL"
    assert "B3" not in detail and "B6" not in detail and "B8 #2396" not in detail
    assert "B9 #2397 (1 test)" in detail
    assert "1 unhandled settlement-rule branch(es)" in detail


def test_fixing_one_branch_removes_exactly_it_from_the_list(tmp_path):
    """Flipping one xfail (its fix removes the test from EXPECTED_XFAILS) changes the
    reported list by exactly that branch."""
    b9 = '"TestB9SourceSubstitution.test_the_capture_records_the_named_station",\n'

    def drop_b9(rel, text):
        if rel != UNIT:
            return text
        assert text.count(b9) == 1, "the B9 registry entry moved"
        return text.replace(b9, "")

    report = R4.read(_tree(tmp_path, drop_b9), ref=None)
    # B9 was the last one open: dropping it from the registry leaves none open. Its
    # xfail MARK is still there, so R4 still FAILs, on that inconsistency alone (a real
    # fix removes both; ``test_zero_unhandled_branches_is_a_pass`` pins the PASS).
    assert report.state == "FAIL"
    assert _open(report) == []
    assert report.problems and all("TestB9SourceSubstitution" in p for p in report.problems)


def test_control_an_unrelated_edit_changes_nothing(tmp_path):
    report = R4.read(
        _tree(tmp_path, lambda rel, text: text + "\n# an unrelated comment\n"), ref=None
    )
    assert _open(report) == _open(R4.read(REPO, ref=None))


_ZERO_UNIT = """\
import pytest


class TestB3LastFairPrice:
    def test_handled_now(self):
        assert True


class TestTheXfailDiscipline:
    EXPECTED_XFAILS = frozenset()
"""
_ZERO_PG = """\
EXPECTED_XFAILS = frozenset()


def test_b6_handled_now():
    assert True
"""


def _synthetic(tmp_path: Path, unit: str, pg: str) -> Path:
    for rel, text in ((UNIT, unit), (PG, pg)):
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text)
    return tmp_path


def test_zero_unhandled_branches_is_a_pass(tmp_path):
    """The state after the last fix: both registries empty and no xfail left."""
    report = R4.read(_synthetic(tmp_path, _ZERO_UNIT, _ZERO_PG), ref=None)
    assert (report.state, report.open, report.problems) == ("PASS", [], [])
    state, detail = R4.row(report)
    assert state == "PASS" and "no strict xfail" in detail


def test_an_xfail_missing_from_its_registry_fails_closed(tmp_path):
    """The registry is the declared list, and it may not under-report: an xfail-marked
    test it omits (the discipline test's job in CI; the scorecard may read a HEAD that
    never ran CI) is a FAIL, never a PASS."""
    pg = _ZERO_PG.replace(
        "def test_b6_handled_now():",
        '@pytest.mark.xfail(strict=True, reason="#2394: still open")\ndef test_b6_handled_now():',
    )
    report = R4.read(_synthetic(tmp_path, _ZERO_UNIT, "import pytest\n" + pg), ref=None)
    assert report.state == "FAIL"
    assert any("test_b6_handled_now" in p and "not in" in p for p in report.problems)


def test_the_real_registry_and_the_real_markers_agree():
    """No problem at HEAD: every registry entry resolves to an xfail with an issue and a
    branch, and every xfail-marked test is in its registry."""
    assert R4.read(REPO, ref=None).problems == []


def test_no_registry_at_all_is_not_instrumented(tmp_path):
    report = R4.read(tmp_path, ref=None)
    assert report.state == "NOT INSTRUMENTED"
    assert R4.row(report)[0] == "NOT INSTRUMENTED"


def test_half_a_registry_fails_closed(tmp_path):
    _tree(tmp_path)
    (tmp_path / PG).unlink()
    report = R4.read(tmp_path, ref=None)
    assert report.state == "FAIL"
    assert any(PG in p for p in report.problems), report.problems


def test_a_registry_entry_without_an_issue_fails_closed(tmp_path):
    # B9's is the last strict xfail (B3 #2393 and B6 #2394 removed the PG file's two).
    def no_issue(rel, text):
        if rel != UNIT:
            return text
        old = 'reason="#2397: the capture'
        assert text.count(old) == 1, "the B9 reason moved"
        return text.replace(old, 'reason="the capture', 1)

    report = R4.read(_tree(tmp_path, no_issue), ref=None)
    assert report.state == "FAIL"
    assert any("test_the_capture_records_the_named_station" in p for p in report.problems), (
        report.problems
    )
    assert R4.row(report)[0] == "FAIL"


def test_a_file_without_its_registry_fails_closed(tmp_path):
    def rename(rel, text):
        return text.replace("EXPECTED_XFAILS", "EXPECTED_XFAILZ") if rel == UNIT else text

    report = R4.read(_tree(tmp_path, rename), ref=None)
    assert report.state == "FAIL"
    assert any(UNIT in p and "EXPECTED_XFAILS" in p for p in report.problems), report.problems


def test_with_a_ref_it_reads_the_committed_blob_not_the_working_tree(tmp_path):
    root = _tree(tmp_path)
    git = ["git", "-C", str(root), "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "init", "-q"], check=True, stdin=subprocess.DEVNULL)
    subprocess.run([*git, "add", "."], check=True, stdin=subprocess.DEVNULL)
    subprocess.run(
        [*git, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "r4"],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    (root / PG).unlink()  # the working tree loses half the registry; HEAD does not
    assert R4.read(root, ref=None).state == "FAIL"
    assert _open(R4.read(root, ref="HEAD")) == _open(R4.read(REPO, ref=None))


@pytest.mark.parametrize("args", [["--root", str(REPO)], ["--root", str(REPO), "--ref", "HEAD"]])
def test_the_cli_prints_one_tab_separated_row(args):
    proc = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "check_r4.py"), *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=True,
    )
    lines = proc.stdout.splitlines()
    assert len(lines) == 1
    state, detail = lines[0].split("\t")
    assert state == "FAIL" and "B9 #2397" in detail
