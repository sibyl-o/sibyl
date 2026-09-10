"""Pilot invariants pinned against the DEPLOY tree (proposal 2026-09-09 step 6).

WIP=1 and no-auto-merge already held before the pilot — by the shape of the
fleet (one non-templated worker unit, one listener driver that drains
serially, no worker timer) and by two switches (``AUTOMERGE_SUSPENDED`` in
code, ``SIBYL_AUTODEV_AUTOMERGE=0`` in every unit). None of that was pinned
by a test, so a future ``sibyl-dispatch-worker@.service`` template or a
re-added polling timer would silently make it WIP=N. This file makes those
facts fail loudly, and pins the two pilot knobs the PR adds to BOTH driver
units (the listener is the live driver on gmk; a knob present on only one
unit is a silent no-op there).
"""

from __future__ import annotations

import re
from pathlib import Path

from sibyl.dispatch import automerge
from sibyl.dispatch.plan_seed import PILOT_CLASS_CHOICES

REPO_ROOT = Path(__file__).resolve().parents[3]
UNIT_DIRS = (REPO_ROOT / "deploy" / "systemd", REPO_ROOT / "deploy" / "systemd-user")
WORKER = REPO_ROOT / "deploy" / "systemd-user" / "sibyl-dispatch-worker.service"
LISTENER = REPO_ROOT / "deploy" / "systemd-user" / "sibyl-dispatch-listener.service"

PILOT_LINES = (
    "Environment=SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL=0",
    "Environment=SIBYL_AUTODEV_PILOT_CLASSES=docs,tests,lint",
)


def _units(pattern: str) -> list[Path]:
    out: list[Path] = []
    for d in UNIT_DIRS:
        out += sorted(p for p in d.iterdir() if re.fullmatch(pattern, p.name))
    return out


def _env(unit: Path, key: str) -> str | None:
    for line in unit.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"Environment={key}="):
            return line.split("=", 2)[2]
    return None


class TestWipIsOne:
    def test_exactly_one_worker_unit_and_it_is_not_templated(self) -> None:
        workers = _units(r"sibyl-dispatch-worker.*\.service")
        assert [p.name for p in workers] == ["sibyl-dispatch-worker.service"], (
            "a templated (`@`) or second worker unit would make WIP>1"
        )
        assert "@" not in WORKER.name

    def test_no_worker_timer_alongside_the_listener(self) -> None:
        """The listener REPLACED the polling timer ('run ONE driver, not both');
        two drainers = two concurrent claude turns."""
        assert _units(r"sibyl-dispatch-worker.*\.timer") == []
        assert LISTENER.is_file()
        assert "@" not in LISTENER.name

    def test_worker_claims_one_task_per_run(self) -> None:
        text = WORKER.read_text(encoding="utf-8")
        assert re.search(r"^ExecStart=.*dispatch_worker\.py --max-tasks 1\s*$", text, re.M)

    def test_listener_drains_serially(self) -> None:
        """`_drain` is a while-loop over run_once — one task at a time."""
        src = (REPO_ROOT / "scripts" / "dispatch_listener.py").read_text(encoding="utf-8")
        assert "def _drain(" in src and "result = run_once_fn()" in src
        assert "Thread" not in src.split("def _drain(", 1)[1].split("def main(", 1)[0]


class TestNoAutoMerge:
    def test_suspended_in_code(self) -> None:
        assert automerge.AUTOMERGE_SUSPENDED is True

    def test_off_in_both_driver_units(self) -> None:
        for unit in (WORKER, LISTENER):
            assert _env(unit, "SIBYL_AUTODEV_AUTOMERGE") == "0", unit.name


class TestPilotKnobs:
    def test_both_driver_units_carry_identical_pilot_lines(self) -> None:
        for unit in (WORKER, LISTENER):
            text = unit.read_text(encoding="utf-8")
            for line in PILOT_LINES:
                assert line in text, f"{unit.name} lacks {line}"
        assert _env(WORKER, "SIBYL_AUTODEV_PILOT_CLASSES") == _env(
            LISTENER, "SIBYL_AUTODEV_PILOT_CLASSES"
        )

    def test_pilot_set_is_the_cheap_reversible_classes(self) -> None:
        """Proposal step 6: pilot on docs sync, tests, lint ratchets — not
        `code`, and never the auto-filed `ops` class."""
        raw = _env(WORKER, "SIBYL_AUTODEV_PILOT_CLASSES") or ""
        classes = {c.strip() for c in raw.split(",") if c.strip()}
        assert classes == {"docs", "tests", "lint"}
        assert classes <= set(PILOT_CLASS_CHOICES)
        assert "code" not in classes and "ops" not in classes

    def test_ops_producer_stamps_a_class_the_pilot_excludes(self) -> None:
        src = (REPO_ROOT / "scripts" / "ops_tickets_to_dispatch.py").read_text(encoding="utf-8")
        assert 'OPS_TASK_CLASS = "ops"' in src
        assert '"class": OPS_TASK_CLASS' in src
