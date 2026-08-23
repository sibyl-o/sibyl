"""The detector exit contract, and the launcher that enforces it (B-1).

Detectors answer two questions with one integer::

    0                    ran clean, detected nothing
    1                    the detector itself broke
    DETECTED_EXIT_CODE   ran to completion AND detected something

systemd calls any non-zero exit ``failed`` unless the unit sets
``SuccessExitStatus``. Permanent unit *files* can carry that; **transient**
units created by ``systemd-run`` inherit nothing. That gap rendered three real
RSI verdicts as crashes — a canary ``HALT``, a ``TERMINAL`` derivation, and (had
it not been caught) a third, because the A7 freeze record's own machine-generated
launch command omitted the property.

**Why 42 and not 2.** Exit 2 is the getopt *usage-error* convention, which makes
it the most crowded code in Unix. Blessing it with ``SuccessExitStatus=2`` would
launder every one of these into "a scientific detection":

===========================  =======================================
producer                     what 2 actually means there
===========================  =======================================
``argparse`` / ``optparse``  bad flag, missing required argument
``click`` / ``typer``        ``UsageError.exit_code`` defaults to 2
CPython itself               unreadable script path; bad interpreter flag
bash                         **parse error — raised before any ERR trap
                             can exist, so it is uncatchable**
bash                         builtin misuse; ``[``/``test`` bad expression
``grep`` ``diff`` ``sed``    error / trouble (getopt convention: any bad
``ls`` ``tar`` ``make``      flag on almost any GNU tool)
``gzip``                     **2 on a mere warning** — a successful
                             compression would read as a detection
``pytest``                   interrupted
===========================  =======================================

42 is unused across this repo and unassigned by any convention we depend on, so
the collision class disappears instead of being policed by a lint that aliasing
defeats. Adopted from panel round F2, 2026-08-23 (7/7 legs rejected both a
blanket ``SuccessExitStatus=2`` and a comment-declared contract).

**Migration.** A launch whose detector still exits 2 fails CLOSED: systemd
expects 42, sees 2, marks the unit failed. That is the safe direction — a missed
migration is loud and costs a red dashboard, never a laundered verdict.

**A7 exemption.** The in-flight A7 lineage pins ``driver_sha256`` in its freeze
record and refuses on drift, so its detectors cannot be remapped until the
experiment seals. Those launches pass ``legacy_detected_code=2`` explicitly; the
exemption is therefore visible in the argv and greppable, never a default.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass

#: Exit status meaning "ran to completion AND detected something".
DETECTED_EXIT_CODE = 42

#: Exit status meaning "the detector itself broke". Reachable only deliberately
#: (``trap 'exit 1' ERR`` in bash; the argparse override in Python).
BROKEN_EXIT_CODE = 1


def build_launch_argv(
    *,
    unit: str,
    command: Sequence[str],
    legacy_detected_code: int | None = None,
) -> list[str]:
    """Build the ``systemd-run`` argv for a detector, exit contract attached.

    ``legacy_detected_code`` overrides :data:`DETECTED_EXIT_CODE` for a lineage
    that cannot be remapped yet (the A7 exemption above). There is deliberately
    no ambient default: an exemption must be written at the call site, so it is
    visible in the recorded launch command and greppable across the repo.
    """
    detected = DETECTED_EXIT_CODE if legacy_detected_code is None else legacy_detected_code
    return [
        "systemd-run",
        "--user",
        f"--unit={unit}",
        f"--property=SuccessExitStatus={detected}",
        *command,
    ]


@dataclass(frozen=True)
class LaunchFinding:
    """One launch site that does not carry the exit contract."""

    source: str
    line: int
    message: str


def _launch_sites(text: str) -> Iterator[tuple[int, str]]:
    """Yield ``(1-based line, joined command)`` for each systemd-run invocation.

    A launch site is a line whose FIRST token is ``systemd-run``. Prose that
    merely names the tool mid-sentence is not a launch site: flagging it would
    train the reader to ignore the lint, which is how a real finding gets missed.
    Backslash continuations are joined so a multi-line command is one site.
    """
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if stripped.split(" ", 1)[0] == "systemd-run":
            start = i
            parts = []
            while i < len(lines):
                cur = lines[i].rstrip()
                parts.append(cur.rstrip("\\").strip())
                if not cur.endswith("\\"):
                    break
                i += 1
            yield start + 1, " ".join(parts)
        i += 1


def lint_launch_text(text: str, *, source: str) -> list[LaunchFinding]:
    """Flag ``systemd-run`` launch sites in *text* that omit the exit contract.

    Runs over **generated artifacts as well as source** — freeze records, plans,
    runbooks. The A7 freeze record was machine-generated, panel-reviewed and
    operator-signed, and its recorded launch command still omitted
    ``SuccessExitStatus``; it was then executed as signed. A lint that only sees
    committed source would have been too late, because the artifact IS the
    launch site (panel F2, Kimi amendment 3).
    """
    findings: list[LaunchFinding] = []
    for line, command in _launch_sites(text):
        if "SuccessExitStatus" in command:
            continue
        findings.append(
            LaunchFinding(
                source=source,
                line=line,
                message=(
                    "systemd-run launch omits --property=SuccessExitStatus: a "
                    f"detector exiting {DETECTED_EXIT_CODE} will be rendered as a "
                    "crash. Launch via build_launch_argv, or state the property "
                    "explicitly."
                ),
            )
        )
    return findings
