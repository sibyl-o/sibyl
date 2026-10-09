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
from sibyl.doctor.probes.positions_vs_broker import PositionsVsBrokerProbe
from sibyl.doctor.probes.state import StateProbe
from sibyl.doctor.probes.units import UnitsProbe
from sibyl.doctor.probes.venue_rules import VenueRulesCapturedProbe, VenueRulesProbe
from sibyl.doctor.probes.weather_straddle import WeatherStraddleProbe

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
#
# `StateProbe` is deliberately NOT in this tuple. It renders FACTS, not verdicts,
# and its only non-OK severity is ERROR (a section it could not read) — on a
# laptop with no systemd that would put every `sibyl doctor run` at exit 3, and
# on gmk it would push a fact table into the daily digest. Its surface is
# `sibyl doctor state`, which has its own exit contract (0 = read completed).
#
# `VenueRulesProbe` is last: it reads the network longest (about 57 paced public GETs,
# about 70 seconds), and a slow venue must not delay the host-level answers.
# `VenueRulesCapturedProbe` (its captured half, #2397) reads only the database.
# `PositionsVsBrokerProbe` (#2508) makes one positions read per broker account: two
# fast authenticated GETs, so it goes before the slow venue walk.
_PROBE_TYPES: tuple[type[Probe], ...] = (
    UnitsProbe,
    CapacityProbe,
    LedgerProbe,
    ParityProbe,
    WeatherStraddleProbe,
    VenueRulesCapturedProbe,
    PositionsVsBrokerProbe,
    VenueRulesProbe,
)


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
    "PositionsVsBrokerProbe",
    "Probe",
    "ProbeResult",
    "Severity",
    "StateProbe",
    "all_probes",
    "SkipProbe",
    "UnitsProbe",
    "VenueRulesCapturedProbe",
    "VenueRulesProbe",
    "WeatherStraddleProbe",
    "get_probe",
    "run_probes",
]
