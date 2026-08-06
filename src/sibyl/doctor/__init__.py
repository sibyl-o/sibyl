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
from sibyl.doctor.probes.parity import ParityProbe
from sibyl.doctor.probes.units import UnitsProbe

# Order matters for output: cheapest and most-often-decisive first. During an
# incident you read top-down and want the host-level picture before the
# domain-level one.
#
# Built LAZILY. `sibyl/cli/__init__.py` imports this module at CLI startup, so
# constructing probes at import time would put them on the path of every `sibyl`
# command — including `sibyl run --paper`. Today's constructors are pure and the
# probe modules import only stdlib (measured: 28.7 ms, no psycopg2/pandas/numpy),
# so nothing breaks; but a diagnostic must never become a startup dependency of
# the trading daemon, and that property should hold by construction rather than
# by everyone remembering it when they add the next probe.
_PROBE_TYPES: tuple[type[Probe], ...] = (UnitsProbe, CapacityProbe, LedgerProbe, ParityProbe)


def all_probes() -> tuple[Probe, ...]:
    """Construct the probe set. Call at command time, never at import."""
    return tuple(cls() for cls in _PROBE_TYPES)


def get_probe(name: str) -> Probe:
    """Look up one probe by name, failing with the valid options listed.

    A bare KeyError here would be a poor experience during an incident, which is
    exactly when this is typed from memory.
    """
    by_name = {p.name: p for p in all_probes()}
    try:
        return by_name[name]
    except KeyError:
        known = ", ".join(sorted(by_name))
        raise KeyError(f"unknown probe {name!r}; available: {known}") from None


__all__ = [
    "CapacityProbe",
    "Finding",
    "LedgerProbe",
    "Probe",
    "ProbeResult",
    "Severity",
    "all_probes",
    "SkipProbe",
    "UnitsProbe",
    "get_probe",
    "run_probes",
]
