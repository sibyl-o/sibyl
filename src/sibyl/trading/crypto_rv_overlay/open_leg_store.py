"""Durable sidecar for ``SamplerState._open_legs`` (open-leg persistence).

Today the soak daemon's open-legs dict is memory-only: a ``Restart=on-failure``
drops in-flight traded-but-unsettled legs while their (complete, correct) skip
rows are already durable on the JSONL ledger -- an asymmetric bias that
silently deletes trades from the soak's paired-PnL evidence. This module makes
``_open_legs`` durable across a restart via a local JSON sidecar file
(network-free, matching the crypto_rv_overlay package's paper-only contract).

Serialized as a JSON **list of leg records** (not an object keyed by a
composite string) -- each record carries its own ``event_ticker`` +
``density_variant``, so the ``(event_ticker, density_variant)`` dict key is
always DERIVABLE from the record rather than encoded as a fragile composite
key. ``dump_legs``/``load_legs`` walk ``OpenLeg``'s fields generically via
``dataclasses.fields``/``asdict`` + ``typing.get_type_hints`` (to find the
datetime fields for ISO 8601 coercion), so a field added to ``OpenLeg`` later
(e.g. a ``picked_off: bool``) round-trips through this module with no edit
here.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import get_type_hints

from sibyl.trading.crypto_rv_overlay.settlement import OpenLeg

logger = logging.getLogger(__name__)

_FIELD_NAMES = {f.name for f in dataclasses.fields(OpenLeg)}
_DATETIME_FIELDS = {name for name, typ in get_type_hints(OpenLeg).items() if typ is datetime}


def dump_legs(legs: dict[tuple[str, str], OpenLeg]) -> str:
    """Pure: dict of open legs -> JSON string (list of records, datetimes as
    ISO 8601). String in/out, no filesystem -- unit-tested independently of
    ``save_to``/``load_from``."""
    records = []
    for leg in legs.values():
        record = dataclasses.asdict(leg)
        for name in _DATETIME_FIELDS:
            value = record.get(name)
            if isinstance(value, datetime):
                record[name] = value.isoformat()
        records.append(record)
    return json.dumps(records)


def load_legs(text: str) -> dict[tuple[str, str], OpenLeg]:
    """Inverse of ``dump_legs``. FAIL-SOFT: any parse/shape error logs a
    warning and returns ``{}`` (a fresh start) rather than raising -- a
    corrupt sidecar must not wedge the daemon in a crash-loop on every
    restart. Losing legs on a corrupt file is the same failure the
    persistence prevents in the common case; it is strictly better than a
    crash-loop."""
    try:
        records = json.loads(text)
        if not isinstance(records, list):
            raise ValueError(f"expected a JSON list, got {type(records).__name__}")
        legs: dict[tuple[str, str], OpenLeg] = {}
        for record in records:
            kwargs = {k: v for k, v in record.items() if k in _FIELD_NAMES}
            for name in _DATETIME_FIELDS:
                if isinstance(kwargs.get(name), str):
                    kwargs[name] = datetime.fromisoformat(kwargs[name])
            leg = OpenLeg(**kwargs)
            legs[(leg.event_ticker, leg.density_variant)] = leg
        return legs
    except Exception:
        logger.warning("load_legs: corrupt open-legs sidecar -> starting fresh", exc_info=True)
        return {}


def save_to(path: Path, legs: dict[tuple[str, str], OpenLeg]) -> None:
    """Atomic write: temp file + ``os.replace``, so a crash mid-write can
    never leave a torn sidecar for the next ``load_from`` to trip over. Never
    raises -- a sidecar write failure must not take down the soak daemon's
    poll loop (mirrors ``ledger.append_soak_event``'s convention)."""
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(dump_legs(legs), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        logger.warning("save_to: write failed for %s", path, exc_info=True)


def load_from(path: Path) -> dict[tuple[str, str], OpenLeg]:
    """Missing file -> ``{}`` (a fresh soak, or first run before any sidecar
    exists). A present-but-corrupt file delegates to ``load_legs``'s
    fail-soft path."""
    path = Path(path)
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        logger.warning("load_from: failed to read %s -> starting fresh", path, exc_info=True)
        return {}
    return load_legs(text)
