"""Sidecar manifest for the r_strategies suite (wave-2 §3.3/§3.5).

``r_strategies/roster.toml`` declares per-sleeve metadata the Python harness
needs but the R contract doesn't carry: kind (strategy vs null vs meta —
nulls/metas are permanently promotion-ineligible), theme (the cull+autopsy
budget key), timeout tier, the pre-registered cost model, and the contract-v2
weights flag. Fail-closed on unknown values (a typo'd kind must never silently
default to a promotable "strategy"); fail-open on a MISSING file or an
UNLISTED sleeve (the roster is additive — an unlisted sleeve gets the
pre-registered defaults, so the manifest can never wedge the weekly run).
"""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

VALID_KINDS = frozenset({"strategy", "null", "meta"})
VALID_BOOKS = frozenset({"neutral", "long_only"})
VALID_PIT = frozenset({"high", "medium", "low"})

DEFAULT_ROSTER_PATH = "r_strategies/roster.toml"


class RosterError(ValueError):
    """A roster row failed validation (fail-closed)."""


@dataclass(frozen=True)
class RosterRow:
    name: str
    kind: str = "strategy"
    theme: str = ""
    timeout_s: int = 900
    cost_bps: float = 5.0
    assumed_daily_turnover: float = 0.25
    book: str = "neutral"
    pit_confidence: str = "high"
    weights: bool = False
    edge: str = ""
    pkg: str = ""

    def __post_init__(self) -> None:
        if self.kind not in VALID_KINDS:
            raise RosterError(f"{self.name}: unknown kind {self.kind!r}")
        if self.book not in VALID_BOOKS:
            raise RosterError(f"{self.name}: unknown book {self.book!r}")
        if self.pit_confidence not in VALID_PIT:
            raise RosterError(f"{self.name}: unknown pit_confidence {self.pit_confidence!r}")
        if self.timeout_s <= 0:
            raise RosterError(f"{self.name}: timeout_s must be positive")
        for field_name, upper in (
            ("cost_bps", 10000.0),
            ("assumed_daily_turnover", 100.0),
        ):
            raw = getattr(self, field_name)
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise RosterError(
                    f"{self.name}: {field_name} must be numeric and non-boolean"
                )
            value = float(raw)
            if not math.isfinite(value) or value < 0 or value > upper:
                raise RosterError(
                    f"{self.name}: {field_name} must be finite and in [0, {upper:g}]"
                )


_FIELD_NAMES = {f.name for f in fields(RosterRow)} - {"name"}


def load_roster(path: str | Path = DEFAULT_ROSTER_PATH) -> dict[str, RosterRow]:
    p = Path(path)
    if not p.exists():
        return {}
    raw = tomllib.loads(p.read_text())
    roster: dict[str, RosterRow] = {}
    for name, row in raw.items():
        if not isinstance(row, dict):
            raise RosterError(f"{name}: roster row must be a table")
        unknown = set(row) - _FIELD_NAMES
        if unknown:
            raise RosterError(f"{name}: unknown roster fields {sorted(unknown)}")
        roster[name] = RosterRow(name=name, **row)
    return roster


def roster_row(roster: dict[str, RosterRow], name: str) -> RosterRow:
    return roster.get(name) or RosterRow(name=name)
