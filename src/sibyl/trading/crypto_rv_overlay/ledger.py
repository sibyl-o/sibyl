"""Phase-C shadow-proof soak JSONL ledger: one row per (event, density variant) decision+outcome.

Follows the same append-only convention as execution/options_trade_log.py and
domains/crypto/llm_signals/snapshot_log.py: mkdir parents, one dict per line,
never raise into the caller on a write failure.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

Side = Literal["yes", "no"]
DensityVariant = Literal["v18", "lognormal"]


@dataclass(frozen=True)
class SoakEvent:
    """One row: a taker decision for one event under one density variant, plus
    its outcome once settled (fields None/unset until settlement lands)."""

    event_ticker: str
    density_variant: DensityVariant
    cycle_id: str
    traded: bool
    side: Side | None
    entry_price_cents: int | None
    n_contracts: int | None
    fee_cents: int | None
    picked_off: bool
    as_halted: bool
    skip_reason: str | None
    opened_at: str | None  # ISO 8601
    settled_at: str | None  # ISO 8601, None until settled
    outcome_yes: bool | None  # None until settled
    event_pnl_cents: float | None  # None until settled (float to allow NaN sanitization)
    # Skip instrumentation (2026-08-13): the soak's first ~3 weeks produced
    # zero legs and the ledger could not say HOW CLOSE any gate came — 48% of
    # skips were spread_out_of_band with no spread recorded. Both default None
    # so pre-instrumentation rows keep loading.
    spread_cents: int | None = None
    net_edge_cents: int | None = None


def _json_safe(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def append_soak_event(path: Path, event: SoakEvent) -> None:
    """Append one SoakEvent as a JSON line. Never raises — a ledger write
    failure must not take down the soak daemon's poll loop."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {k: _json_safe(v) for k, v in asdict(event).items()}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, default=str) + "\n")
    except Exception:
        logger.warning("append_soak_event: write failed for %s", path, exc_info=True)


def load_soak_events(path: Path) -> list[SoakEvent]:
    """Read all rows from the ledger. Missing file -> []. Malformed lines are
    skipped (logged), not fatal — a soak that's run for days shouldn't lose
    everything to one corrupted line."""
    if not path.exists():
        return []
    events: list[SoakEvent] = []
    field_names = {f.name for f in dataclasses.fields(SoakEvent)}
    with open(path, encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                events.append(SoakEvent(**{k: v for k, v in row.items() if k in field_names}))
            except Exception:
                logger.warning("load_soak_events: skipping malformed line %d in %s", lineno, path)
    return events
