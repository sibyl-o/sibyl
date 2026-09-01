"""Exit-code contract for the `scripts/sibyl_alert_*.sh` family (#1613).

The three alert scripts share one vocabulary, and its whole point is that a
machine — `scripts/unit_liveness_sweeper.py`, via systemd's failed-unit list —
can distinguish these three states:

    0  ran clean, nothing found
    42 ran to completion AND detected something (alerted, or cooldown-suppressed)
    1  the script itself broke

Before #1613 a detection exited 1, which systemd rendered FAILED. Two bad
consequences, both live: the liveness sweeper filed an incident about the
WATCHDOG on every legitimate alert (16 of 22 open incidents on 2026-08-06 were
unit-liveness rows), and because `set -euo pipefail` also surfaces a crash as
exit 1, "I found a problem" and "I am broken" were the same state — so a dead
watchdog was invisible.

These tests execute the real scripts. They are deliberately BEHAVIORAL rather
than grep-based: the trap's whole job is to override what `set -e` would
otherwise propagate, and only running it proves that.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"
_ALERT_SCRIPTS = [
    "sibyl_alert_process_watchdog.sh",
    "sibyl_alert_killswitch.sh",
    "sibyl_alert_ipc_stale.sh",
]
_UNITS = {
    "deploy/systemd-user/sibyl-process-watchdog.service": "SuccessExitStatus=42",
    "deploy/systemd-user/sibyl-killswitch-monitor.service": "SuccessExitStatus=42",
    "deploy/systemd/sibyl-ipc-staleness.service": "SuccessExitStatus=42",
}


@pytest.mark.parametrize("name", _ALERT_SCRIPTS)
def test_script_is_syntactically_valid(name: str) -> None:
    assert subprocess.run(["bash", "-n", str(_SCRIPTS_DIR / name)]).returncode == 0


@pytest.mark.parametrize("name", _ALERT_SCRIPTS)
def test_every_alert_script_traps_errors_to_exit_1(name: str) -> None:
    """The trap is what makes exit 2 safe to treat as success.

    Without it `set -e` propagates the FAILING COMMAND's status, and `grep`
    exits 2 on error — so a crash would render as "detected and handled", i.e.
    SUCCESS. That is strictly worse than the ambiguity this change removes.
    """
    body = (_SCRIPTS_DIR / name).read_text()
    # `-E` (errtrace) is load-bearing: without it bash does NOT inherit the ERR
    # trap into functions/subshells/command substitutions, so a failure inside
    # `emit_alert` exits with the FAILING COMMAND's status — and a status of 2
    # would be read as a DETECTION. Parse the DIRECTIVE, not raw text: the
    # preamble comment quotes the old `set -euo pipefail` to explain the change.
    directives = [ln.strip() for ln in body.splitlines() if ln.strip().startswith("set -")]
    assert "set -eEuo pipefail" in directives, f"{name}: set directives {directives}"
    assert "trap 'exit 1' ERR" in body


@pytest.mark.parametrize("name", _ALERT_SCRIPTS)
def test_no_alert_script_exits_1_deliberately(name: str) -> None:
    """Exit 1 must be reachable ONLY via the trap (i.e. a genuine crash).

    A deliberate `exit 1` would reintroduce the conflation: the sweeper cannot
    tell such an exit from a crash.
    """
    lines = (_SCRIPTS_DIR / name).read_text().splitlines()
    # Regex, not equality: `exit 1  # still fine right?` would slip past an
    # exact match and silently reintroduce the conflation (panel finding).
    exit_1 = re.compile(r"^\s*exit\s+1\s*(#.*)?$")
    offenders = [(i + 1, ln) for i, ln in enumerate(lines) if exit_1.match(ln) and "trap" not in ln]
    assert offenders == [], f"{name} has deliberate exit-1 site(s): {offenders}"


# --------------------------------------------------------------------------
# Behavioral: the trap actually overrides what `set -e` would propagate.
# --------------------------------------------------------------------------

_PREAMBLE = "set -euo pipefail\ntrap 'exit 1' ERR\n"


@pytest.mark.parametrize(
    ("body", "expected", "why"),
    [
        ("exit 0", 0, "deliberate clean exit is untouched by the trap"),
        ("exit 42", 42, "deliberate DETECTION exit is untouched by the trap"),
        ("grep -q x /nonexistent-file-xyz", 1, "grep's error status 2 is forced to 1"),
        ("python3 -c 'import sys; sys.exit(2)'", 1, "a child exiting 2 is forced to 1"),
        # The collision MOVED to 42 — it did not disappear. A helper that
        # incidentally exits 42 must not masquerade as a detection, and the trap
        # is the only thing standing between it and a blessed success.
        ("python3 -c 'import sys; sys.exit(42)'", 1, "a child exiting 42 is forced to 1"),
        ("false", 1, "a plain failure stays 1"),
    ],
)
def test_trap_semantics(tmp_path: Path, body: str, expected: int, why: str) -> None:
    """Pins the exact property the unit files' SuccessExitStatus=42 relies on.

    `exit 42` MUST survive (it is the detection signal) while every crash — even
    one whose natural status is 2 — MUST become 1.

    Since the remap the trap is defence in depth rather than the load-bearing
    guard: 2 is no longer blessed, so a usage-error status fails the unit on its
    own. The trap still earns its place by forcing every OTHER crash status to 1.
    """
    script = tmp_path / "probe.sh"
    script.write_text(f"#!/usr/bin/env bash\n{_PREAMBLE}{body}\n")
    script.chmod(0o755)
    got = subprocess.run([str(script)], capture_output=True).returncode
    assert got == expected, f"{why}: expected {expected}, got {got}"


@pytest.mark.parametrize(("unit", "expected"), _UNITS.items())
def test_units_treat_detection_as_success_and_nothing_else(unit: str, expected: str) -> None:
    """All three units must agree on `SuccessExitStatus=42`.

    Two live defects sit behind this one assertion. `sibyl-ipc-staleness.service`
    once carried `SuccessExitStatus=1 2`, which rendered a CRASHED script as
    success. And while the detection code was 2, every unit here blessed the
    getopt usage-error status, so a bad flag or a broken `grep` was laundered
    into "detected and handled". Asserting the exact directive list is what keeps
    either from creeping back.
    """
    text = (Path(__file__).resolve().parents[3] / unit).read_text()
    # Parse DIRECTIVES, not raw text: these files explain the old value in a
    # comment ("This was `SuccessExitStatus=1 2`, which rendered a CRASHED
    # script as success"), and a substring check would flag that prose as a
    # live setting. Caught by this very test on first run.
    directives = [
        ln.strip() for ln in text.splitlines() if ln.strip().startswith("SuccessExitStatus=")
    ]
    assert directives == [expected], f"{unit}: effective directives {directives}"


@pytest.mark.parametrize("name", _ALERT_SCRIPTS)
def test_alert_delivery_failure_is_not_swallowed(name: str) -> None:
    """An undelivered alert must NOT report success.

    Post-#1613 a detection exits 2 = SUCCESS. If `telegram_notify` failure were
    still swallowed by `|| true`, the alert would be blackholed AND the unit
    green — strictly worse than before, when a detection at least showed red.
    """
    body = (_SCRIPTS_DIR / name).read_text()
    assert "telegram_notify" in body
    # Only the INVOCATION matters. `source .../telegram_notify.sh … || true` is
    # legitimately tolerant — a missing library is handled by the `command -v`
    # guard, and a hard failure there would break the script for a reason that
    # has nothing to do with delivery. Match calls that pass arguments.
    offenders = [
        ln
        for ln in body.splitlines()
        if "|| true" in ln and re.search(r'(?<!source )\btelegram_notify\s+"', ln)
    ]
    assert offenders == [], f"{name}: delivery failure masked: {offenders}"


def test_err_trap_is_inherited_into_functions(tmp_path: Path) -> None:
    """The exact hole `-E` closes, and why the preamble is not just style.

    Without errtrace, a helper exiting 2 propagates 2 — which SuccessExitStatus=2
    renders as a DETECTION, i.e. a crashed script reported as a successful catch.
    """

    def run(preamble: str) -> int:
        script = tmp_path / f"fn_{abs(hash(preamble))}.sh"
        script.write_text(
            "#!/usr/bin/env bash\n"
            f"{preamble}\n"
            "trap 'exit 1' ERR\n"
            "helper() { python3 -c 'import sys; sys.exit(2)'; }\n"
            "helper\n"
        )
        script.chmod(0o755)
        return subprocess.run([str(script)], capture_output=True).returncode

    assert run("set -euo pipefail") == 2, "without -E the trap is NOT inherited (the bug)"
    assert run("set -eEuo pipefail") == 1, "with -E a crash in a function becomes 1"


# --------------------------------------------------------------------------
# HOME guard — a LIVE dead watchdog, found by #1613 the moment it shipped
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", _ALERT_SCRIPTS)
def test_alert_scripts_default_HOME_for_system_scope(name: str) -> None:
    """systemd SYSTEM-scope units run as root with no HOME, which is fatal
    under `set -u` at `export PATH="$HOME/.local/bin:$PATH"`.

    This was not hypothetical. `sibyl-ipc-staleness.service` is system-scope and
    died on EVERY run at that line — while its old `SuccessExitStatus=1 2`
    reported the crash as success, so the IPC staleness checker was
    non-functional and invisible. #1613 narrowed the unit to `2`, the unit went
    red within 60 seconds, and this bug surfaced.

    Applied to all three scripts, not just the system-scope one, so moving a
    unit between scopes cannot resurrect it.
    """
    body = (_SCRIPTS_DIR / name).read_text()
    lines = body.splitlines()
    guard = next(
        (i for i, ln in enumerate(lines) if ln.strip() == ': "${HOME:=/home/sibyl}"'), None
    )
    assert guard is not None, f"{name}: missing the HOME default"
    use = next(
        (i for i, ln in enumerate(lines) if "$HOME" in ln and ln.strip().startswith("export")), None
    )
    assert use is not None, f"{name}: expected an `export …$HOME…` line"
    assert guard < use, f"{name}: HOME guard must precede its first use (guard={guard}, use={use})"


def test_home_guard_actually_prevents_the_crash(tmp_path: Path) -> None:
    """Behavioral: the guard is what makes a no-HOME run survive, not decoration."""

    def run(preamble: str) -> int:
        script = tmp_path / f"h_{abs(hash(preamble))}.sh"
        script.write_text(
            "#!/usr/bin/env bash\nset -eEuo pipefail\ntrap 'exit 1' ERR\n"
            f"{preamble}"
            'export PATH="$HOME/.local/bin:$PATH"\n'
        )
        script.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k != "HOME"}
        return subprocess.run([str(script)], capture_output=True, env=env).returncode

    assert run("") == 1, "without the guard, an unset HOME kills the script (the live bug)"
    assert run(': "${HOME:=/home/sibyl}"\n') == 0, "with the guard it runs clean"


# --------------------------------------------------------------------------
# Tree-wide exit-contract invariants.
#
# The narrow version of this only checked the three _ALERT_SCRIPTS units, which
# left four migrated units and the whole rest of the tree free to regress. A
# panel round caught that, and caught that `sibyl-dispatch-worker` was blessing
# 2 the entire time under the label "per-unit codes".
# --------------------------------------------------------------------------

_REPO = Path(__file__).resolve().parents[3]

#: Every unit migrated to the house rule: it MUST bless 42 and MUST NOT bless 2.
_MIGRATED = [
    "deploy/systemd-user/sibyl-process-watchdog.service",
    "deploy/systemd-user/sibyl-killswitch-monitor.service",
    "deploy/systemd/sibyl-ipc-staleness.service",
    "deploy/systemd-user/sibyl-anomaly-triage.service",
    "deploy/systemd-user/sibyl-explain-consumer.service",
    "deploy/systemd-user/sibyl-crypto-llm-challenger.service",
    "deploy/systemd-user/sibyl-sleeve-producer.service",
    "deploy/systemd-user/sibyl-dispatch-worker.service",
    # Migrated off the inverse convention 2026-08-26:
    "deploy/systemd/sibyl-daily-reconciler.service",
    "deploy/systemd/sibyl-network-postboot.service",
    "deploy/systemd-user/sibyl-price-cache-seam-audit.service",
    "deploy/systemd-user/sibyl-positions-reconcile.service",
]

#: The four former INVERSE-convention units (0=clean, 1=DETECTED, 2+=broke),
#: migrated to the house rule on 2026-08-26. Blessing 1 also blessed the DEFAULT
#: crash status — Python's uncaught-exception exit and bash's `set -u` death —
#: so a crashed run rendered as a finding. They are now in _MIGRATED and the
#: inverse convention no longer exists in this tree.
_INVERSE: list[str] = []

#: Blessing anything here is allowed only with a reviewed reason. openclaw's 143
#: is SIGTERM (128+15) on a deliberate stop; incident-sweep's 3 is its own code.
_WAIVED = {
    "deploy/systemd-user/openclaw-gateway.service",
    "deploy/systemd-user/sibyl-incident-sweep.service",
}


def _blessed_codes(unit: str) -> list[str]:
    """Effective SuccessExitStatus codes, parsed as DIRECTIVES not substrings.

    These files explain retired values in comments ("This was
    `SuccessExitStatus=1 2`"), and a substring check would read that prose as a
    live setting.
    """
    codes: list[str] = []
    for ln in (_REPO / unit).read_text().splitlines():
        s = ln.strip()
        if s.startswith("SuccessExitStatus="):
            codes.extend(s.split("=", 1)[1].split())
    return codes


@pytest.mark.parametrize("unit", _MIGRATED)
def test_migrated_units_bless_42_and_never_2(unit: str) -> None:
    """The property the remap buys, asserted on BOTH sides.

    2 is the getopt usage-error convention — argparse, click, a bash parse
    error, `grep` on a missing file. While these units blessed 2, every one of
    those crashes rendered as success. Measured on gmk (systemd 257.13):
    `exit 2` under `SuccessExitStatus=2` reports `Result=success`,
    indistinguishable from a real detection.

    Asserting 42 IS present matters as much as 2 being absent: a unit that
    blesses neither would fail on every legitimate detection.
    """
    codes = _blessed_codes(unit)
    assert codes, f"{unit}: no SuccessExitStatus directive at all"
    assert "42" in codes, f"{unit}: does not bless the detection code 42 ({codes})"
    assert "2" not in codes, f"{unit}: still blesses the usage-error status 2 ({codes})"
    assert "1" not in codes, f"{unit}: blesses 1, which is reserved for 'the script broke'"


@pytest.mark.parametrize("unit", _INVERSE)
def test_inverse_units_keep_their_own_convention(unit: str) -> None:
    """The four inverse units must not drift toward the house rule piecemeal.

    They read 0=clean, 1=DETECTED, 2+=broke. Migrating them is a separate,
    per-unit change: their scripts would have to move detection off 1 first, and
    a half-migration (unit blessing 42 while the script still exits 1) renders
    every real detection FAILED.
    """
    codes = _blessed_codes(unit)
    assert "42" not in codes, f"{unit}: inverse-convention unit drifted onto 42 ({codes})"
    assert "2" not in codes, f"{unit}: inverse-convention unit blesses 2 ({codes})"


def test_no_unit_in_the_tree_blesses_bare_2_without_a_waiver() -> None:
    """Tree-wide backstop: catches a NEW unit reintroducing the collision.

    Scoped tests only guard the units someone remembered to list. This one fails
    on any unit file anywhere that blesses 2 — which is how `sibyl-dispatch-
    worker` (`SuccessExitStatus=2 3`) went unnoticed while being described as
    "per-unit codes, untouched".
    """
    offenders = []
    for path in sorted((_REPO / "deploy").rglob("*.service")):
        rel = str(path.relative_to(_REPO))
        if rel in _WAIVED:
            continue
        if "2" in _blessed_codes(rel):
            offenders.append(rel)
    assert offenders == [], f"units blessing the usage-error status 2: {offenders}"


def test_no_unit_in_the_tree_blesses_bare_1() -> None:
    """1 is reserved for "the script broke" and must never be a success status.

    This is the backstop for the defect that motivated the 2026-08-26 migration:
    four units carried `SuccessExitStatus=0 1` on the reasoning that 1 meant
    DETECTED. But 1 is also the DEFAULT crash status — Python exits 1 on an
    uncaught exception, bash exits 1 on a `set -u` death — so those units
    rendered a crashed run as a successful finding. There is no waiver list
    here on purpose: unlike 2 (which a per-unit code might legitimately use),
    blessing 1 always re-creates that ambiguity.
    """
    offenders = []
    for path in sorted((_REPO / "deploy").rglob("*.service")):
        rel = str(path.relative_to(_REPO))
        if "1" in _blessed_codes(rel):
            offenders.append(rel)
    assert offenders == [], f"units blessing the crash status 1: {offenders}"
