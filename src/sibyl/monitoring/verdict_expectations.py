"""B-7 / D3: launch-time registration — the only absence oracle that survives.

**Why not polling.** A transient ``systemd-run`` unit without
``--remain-after-exit`` goes active → *gone*, and because a blessed exit is
``Result=success`` first, the inactive window is effectively instant. You would
rarely observe the transition, and if the collector is down across a run's whole
life it observes nothing at all — which is precisely the window B-7 exists for.
Registration at launch is the last write-point that still exists after systemd
has forgotten the unit.

**Why two deadlines.** One number cannot serve this repo. ``sibyl-a7-collect``'s
own envelope is 11–22 hours — a 2× variance — while a canary is minutes. A single
deadline either false-pages on a slow-but-healthy run or is set so loose it never
fires. Soft is "mention it"; hard is "this verdict is not coming".

**Why supersession.** When attempt N+1 registers, attempt N's unresolved absence
must resolve to :data:`SUPERSEDED`. Without it a runner with 3–6 rounds pages on
every retry, and the retry itself becomes the alarm.

**Honest residual.** Registration only covers launches that go through the
builder. ``sibyl-a7-collect`` is a hand-launched transient that was never
registered, and nothing here covers it — its absence detector is the stopgap
watcher. CI cannot see a command typed at a shell. The complement is
:data:`UNREGISTERED_RUN` (an *active* research unit with no expectation row),
which is polling demoted to where it is strong: catching ``active``, for which a
long run gives hours of window, rather than ``active→inactive``, which is a race
you lose.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sibyl.monitoring.verdict_ledger import Verdict

#: A verdict for this lineage arrived. Nothing to do.
PRESENT = "PRESENT"

#: Inside the soft deadline with nothing yet — a run in flight, not a loss.
STALE_RUNNING = "STALE_RUNNING"

#: Past soft, inside hard. Belongs in a digest; never a page, because a7's own
#: envelope makes "late" the normal case for a healthy run.
OVERDUE = "OVERDUE"

#: Past the hard deadline with no verdict. The verdict is not coming.
NO_ARTIFACT = "NO_ARTIFACT"

#: A later attempt for the same run registered, so this one is moot.
SUPERSEDED = "SUPERSEDED"

#: An *active* research unit with no expectation row — someone launched outside
#: the builder. Reported so a bypass degrades loudly rather than silently.
UNREGISTERED_RUN = "UNREGISTERED_RUN"

#: The only states that reach the operator. Everything else is recorded.
_ACTIONABLE = frozenset({NO_ARTIFACT, UNREGISTERED_RUN})


def is_actionable(state: str) -> bool:
    """Does this resolution warrant paging a human?"""
    return state in _ACTIONABLE


@dataclass(frozen=True)
class Expectation:
    """A run we were told to expect a verdict from.

    Written **before** the launch; a failed launch must cancel the row. A failed
    registration is a hard launch failure, not a log line — an unregistered run
    is invisible to absence detection, and false absence (paged, dismissed) is
    strictly better than silent absence.
    """

    run: str
    attempt: str
    launched_at: float
    soft_deadline_s: float
    hard_deadline_s: float

    def to_row(self) -> dict[str, Any]:
        return {
            "run": self.run,
            "attempt": self.attempt,
            "launched_at": self.launched_at,
            "soft_deadline_s": self.soft_deadline_s,
            "hard_deadline_s": self.hard_deadline_s,
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> Expectation:
        return cls(
            run=str(row["run"]),
            attempt=str(row["attempt"]),
            launched_at=float(row["launched_at"]),
            soft_deadline_s=float(row["soft_deadline_s"]),
            hard_deadline_s=float(row["hard_deadline_s"]),
        )


@dataclass(frozen=True)
class Resolution:
    """What became of one expectation."""

    expectation: Expectation
    state: str
    actionable: bool
    headline: str


def _superseded_by(exp: Expectation, expectations: list[Expectation]) -> Expectation | None:
    """A later-launched expectation for the SAME run, if any.

    Per-run, never global: a different experiment starting does not make this
    one moot.
    """
    later = [
        e
        for e in expectations
        if e.run == exp.run and e.attempt != exp.attempt and e.launched_at > exp.launched_at
    ]
    return max(later, key=lambda e: e.launched_at) if later else None


def resolve(
    exp: Expectation,
    *,
    verdicts: list[Verdict],
    expectations: list[Expectation],
    now: float,
) -> Resolution:
    """Decide what happened to *exp*.

    Order is deliberate. Presence wins over everything — a verdict that arrived
    is not late. Supersession is checked **before** the deadlines, so an expired
    attempt with a live successor cannot page; otherwise the retry itself becomes
    the alarm, which for a 3–6 round runner is a guaranteed storm.
    """
    if any(v.run == exp.run and v.attempt == exp.attempt for v in verdicts):
        return Resolution(exp, PRESENT, False, f"{exp.run}/{exp.attempt}: verdict received")

    newer = _superseded_by(exp, expectations)
    if newer is not None:
        return Resolution(
            exp,
            SUPERSEDED,
            False,
            f"{exp.run}/{exp.attempt}: superseded by attempt {newer.attempt}",
        )

    elapsed = now - exp.launched_at
    if elapsed > exp.hard_deadline_s:
        return Resolution(
            exp,
            NO_ARTIFACT,
            True,
            (
                f"{exp.run}/{exp.attempt} registered {elapsed / 3600:.1f}h ago and wrote NO "
                f"verdict artifact (hard deadline {exp.hard_deadline_s / 3600:.1f}h). The exit "
                "status cannot carry the verdict, so it is unrecoverable — a lost result, "
                "not a quiet run."
            ),
        )
    if elapsed > exp.soft_deadline_s:
        return Resolution(
            exp,
            OVERDUE,
            False,
            f"{exp.run}/{exp.attempt} overdue: {elapsed / 3600:.1f}h elapsed, no verdict yet",
        )
    return Resolution(
        exp,
        STALE_RUNNING,
        False,
        f"{exp.run}/{exp.attempt} running: {elapsed / 3600:.1f}h elapsed",
    )
