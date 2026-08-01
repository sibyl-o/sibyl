"""Read-only interrogation of the live system — the ``sibyl doctor`` probes.

Each probe answers a question that previously required hand-building an
instrument. See :mod:`sibyl.doctor.probe` for the contract and the incident that
motivated its shape.
"""

from __future__ import annotations

from sibyl.doctor.probe import (
    Finding,
    Probe,
    ProbeResult,
    Severity,
    SkipProbe,
    run_probes,
)
from sibyl.doctor.probes.capacity import CapacityProbe
from sibyl.doctor.probes.ledger import LedgerProbe
from sibyl.doctor.probes.units import UnitsProbe

# Order matters for output: cheapest and most-often-decisive first. During an
# incident you read top-down and want the host-level picture before the
# domain-level one.
PROBES: tuple[Probe, ...] = (
    UnitsProbe(),
    CapacityProbe(),
    LedgerProbe(),
)

_BY_NAME = {p.name: p for p in PROBES}


def get_probe(name: str) -> Probe:
    """Look up one probe by name, failing with the valid options listed.

    A bare KeyError here would be a poor experience during an incident, which is
    exactly when this is typed from memory.
    """
    try:
        return _BY_NAME[name]
    except KeyError:
        known = ", ".join(sorted(_BY_NAME))
        raise KeyError(f"unknown probe {name!r}; available: {known}") from None


__all__ = [
    "PROBES",
    "CapacityProbe",
    "Finding",
    "LedgerProbe",
    "Probe",
    "ProbeResult",
    "Severity",
    "SkipProbe",
    "UnitsProbe",
    "get_probe",
    "run_probes",
]
