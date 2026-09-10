"""Pilot invariants pinned against the DEPLOY tree (proposal 2026-09-09 step 6).

WIP=1 and no-auto-merge already held before the pilot — by the shape of the
fleet (one non-templated worker unit, one listener driver that drains
serially, no worker timer) and by two switches (``AUTOMERGE_SUSPENDED`` in
code, ``SIBYL_AUTODEV_AUTOMERGE=0`` in every unit). None of that was pinned
by a test, so a future ``sibyl-dispatch-worker@.service`` template or a
re-added polling timer would silently make it WIP=N. This file makes those
facts fail loudly, and pins the pilot's FLIP CHANNEL on BOTH driver units
(the listener is the live driver on gmk; a knob present on only one unit is a
silent no-op there).

The channel is a repo-shipped ``EnvironmentFile=`` read AFTER
``/etc/sibyl/env``, not an ``Environment=`` line, because ``systemd.exec(5)``
says: *"Settings from these files override settings made with Environment=.
If the same variable is set twice from these files, the files will be read in
the order they are specified and the later setting will override the earlier
setting."* ``/etc/sibyl/env`` already defines
``SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL``, so the ``Environment=`` line this
PR originally shipped for THAT key would have been a no-op on gmk (panel R3
— measured against the man page, not voted on). It also shipped one for
``SIBYL_AUTODEV_PILOT_CLASSES``, which this PR introduces and
``/etc/sibyl/env`` therefore cannot define; that one WOULD have taken effect
(panel round 2, S6). Both knobs live in the file regardless, so the flip is
one edit in one place and stays correct if the key is ever added to
``/etc/sibyl/env``.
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

PILOT_ENV_FILE = REPO_ROOT / "deploy" / "env" / "dispatch-pilot.env"
PILOT_ENV_LINE = "EnvironmentFile=/home/sibyl/sibyl/deploy/env/dispatch-pilot.env"
BASE_ENV_LINE = "EnvironmentFile=/etc/sibyl/env"
PILOT_KEYS = ("SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL", "SIBYL_AUTODEV_PILOT_CLASSES")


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


def _file_env(key: str) -> str | None:
    """A value assigned in the shipped pilot env file (comments ignored)."""
    for line in PILOT_ENV_FILE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        if name.strip() == key:
            return value.strip()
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


class TestPilotFlipChannel:
    """R3 — the knobs must live in a file read AFTER /etc/sibyl/env."""

    def test_both_driver_units_reference_the_shipped_env_file(self) -> None:
        for unit in (WORKER, LISTENER):
            assert PILOT_ENV_LINE in unit.read_text(encoding="utf-8"), (
                f"{unit.name} lacks {PILOT_ENV_LINE}"
            )
        assert PILOT_ENV_FILE.is_file()

    def test_the_pilot_file_is_read_after_etc_sibyl_env(self) -> None:
        """ "…the files will be read in the order they are specified and the
        later setting will override the earlier setting." /etc/sibyl/env
        already defines SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL, so being LATER
        is the whole mechanism."""
        for unit in (WORKER, LISTENER):
            lines = unit.read_text(encoding="utf-8").splitlines()
            assert lines.index(PILOT_ENV_LINE) > lines.index(BASE_ENV_LINE), unit.name

    def test_the_pilot_file_is_not_optional(self) -> None:
        """No leading `-`: a missing file must fail the unit. Silently
        skipping it would leave SIBYL_AUTODEV_PILOT_CLASSES UNSET, which is
        the filter OFF — every queued row claimable."""
        for unit in (WORKER, LISTENER):
            text = unit.read_text(encoding="utf-8")
            assert f"EnvironmentFile=-{PILOT_ENV_LINE.split('=', 1)[1]}" not in text, unit.name

    def test_no_unit_tries_to_set_a_pilot_knob_with_environment(self) -> None:
        """An `Environment=` line for these keys is a silent no-op on gmk."""
        for unit in (WORKER, LISTENER):
            for key in PILOT_KEYS:
                assert _env(unit, key) is None, f"{unit.name} sets {key} via Environment="

    def test_the_pilot_ships_paused(self) -> None:
        """Panel R13: the listener is a live `Restart=always` driver, so an
        ACTIVE class set means pre-existing queued rows of those classes
        auto-claim on the next restart — a `git pull` would be the decision.
        Set-but-empty = filter ON with an empty set = nothing claims."""
        assert _file_env("SIBYL_AUTODEV_PILOT_CLASSES") == ""
        assert _file_env("SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL") == "0"

    def test_the_reviewed_set_is_documented_in_the_file(self) -> None:
        """The operator's next gesture must be spelled out where they will be
        standing when they make it."""
        text = PILOT_ENV_FILE.read_text(encoding="utf-8")
        assert "docs,tests,lint" in text
        classes = {"docs", "tests", "lint"}
        assert classes <= set(PILOT_CLASS_CHOICES)
        assert "code" not in classes and "ops" not in classes
        assert "systemctl --user restart sibyl-dispatch-listener" in text

    def test_ops_producer_stamps_a_class_the_pilot_excludes(self) -> None:
        src = (REPO_ROOT / "scripts" / "ops_tickets_to_dispatch.py").read_text(encoding="utf-8")
        assert 'OPS_TASK_CLASS = "ops"' in src
        assert '"class": OPS_TASK_CLASS' in src
