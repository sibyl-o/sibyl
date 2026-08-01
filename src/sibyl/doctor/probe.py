"""The probe contract: every answer carries the primitives it was derived from.

WHY THIS SHAPE. On 2026-07-31 a 13 GB memory incident took hours to root-cause,
and most of that time was spent on wrong intuitions that a 30-second check would
have killed. The three that cost the most:

  * "growth is 3.5 GB/hour"   — that was RSS / uptime. An AVERAGE reported as a
                                RATE. The process was flat; it had loaded once.
  * "8.3 index generations"   — correct arithmetic on the wrong denominator (the
                                287 MB output file, not the 2.34 GB input).
  * "it must be numpy/pandas" — a 13 GB Python process usually is. This one held
                                2 arrays totalling 0.00 GB.

Each was a plausible mechanism stated as a conclusion. So :class:`Finding` makes
that impossible to do accidentally: ``measured`` is REQUIRED and holds raw
values with their units, and any conclusion drawn from them goes in ``inferred``
where it is rendered under a different label. A probe cannot report "3.5 GB/hour"
without also showing the RSS and the uptime it divided.

The rule this encodes: **a good explanation is a starting condition, not a
stopping condition.** The stopping condition is a measurement.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


class Severity(enum.IntEnum):
    """Ordered so ``max()`` over findings gives the run's exit severity."""

    OK = 0
    NOTE = 1
    WARN = 2
    CRITICAL = 3

    @property
    def label(self) -> str:
        return self.name


@dataclass(frozen=True)
class Finding:
    """One answer from one probe.

    ``measured`` is required and must hold the RAW inputs — the numbers actually
    read from the system, with units in the key name (``rss_bytes``,
    ``uptime_seconds``). ``inferred`` is for anything derived, computed, or
    concluded, and is rendered separately so a reader can always tell which is
    which.

    If a probe wants to report a rate, it puts the rate in ``inferred`` and both
    of its inputs in ``measured``. That is the whole point.
    """

    probe: str
    severity: Severity
    headline: str
    measured: dict[str, Any]
    inferred: str | None = None
    remedy: str | None = None

    def __post_init__(self) -> None:
        if not self.measured:
            raise ValueError(
                f"Finding({self.probe!r}) has no `measured` values. Every finding "
                "must carry the raw numbers it was derived from — that is the "
                "point of this class. If a probe genuinely measured nothing, say "
                "so explicitly, e.g. measured={'rows_examined': 0}."
            )


@dataclass
class ProbeResult:
    """Everything one probe produced, including why it could not run."""

    probe: str
    findings: list[Finding] = field(default_factory=list)
    skipped: str | None = None  # reason, if the probe could not run at all
    error: str | None = None  # unexpected failure; never aborts the run

    @property
    def severity(self) -> Severity:
        if self.error:
            return Severity.WARN
        return max((f.severity for f in self.findings), default=Severity.OK)


@runtime_checkable
class Probe(Protocol):
    """A read-only question about the live system.

    Probes MUST NOT mutate anything. `sibyl doctor` is run during incidents, on
    a box that may already be unhealthy, and a diagnostic that changes state is
    worse than no diagnostic.
    """

    name: str
    summary: str

    def run(self) -> Iterable[Finding]: ...


def run_probes(probes: Sequence[Probe]) -> list[ProbeResult]:
    """Run every probe, isolating failures.

    One broken probe must not deny you the other answers — during an incident
    the probe most likely to crash is the one nearest the problem.
    """
    results: list[ProbeResult] = []
    for probe in probes:
        result = ProbeResult(probe=probe.name)
        try:
            result.findings = list(probe.run())
        except SkipProbe as exc:
            result.skipped = str(exc)
        except Exception as exc:  # noqa: BLE001 - diagnostics must not cascade
            result.error = f"{type(exc).__name__}: {exc}"
        results.append(result)
    return results


class SkipProbe(Exception):
    """Raised by a probe that cannot run here (wrong host, missing dep).

    Distinct from an error: "no systemd on this machine" is a fact about where
    you are running, not a fault. It is reported as SKIPPED, not as a pass —
    silently returning no findings would read as "checked, all clear".
    """
