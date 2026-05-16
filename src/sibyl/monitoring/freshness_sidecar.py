"""Shared `.last_check` sidecar writer + reader (Phase B #21 / audit D2).

The sidecar pattern was introduced by PRs #82/#84 in the equities
ingestion module to mark "ingest ran, no exceptions" for sparse
event-driven sources (analyst ratings, SEC filings, insider txns).
Without it, per-ticker parquet mtimes drift past the dashboard's
freshness threshold even when ingest is healthy and cached data is
still correct.

This module extracts the writer (originally
``equities/ingestion.py:_write_last_check_sidecar``) into a shared
helper so other domains can use the same pattern. Weather is the
first additional caller (audit D2).

Schema of ``.last_check``::

    {
      "checked_at": "2026-05-15T18:30:00+00:00",  // ISO 8601
      "source":     "kalshi_scanner",
      "universe_size": 142,
      "tickers_with_signals": 7,
      "global_records_seen": 28350  // optional
    }

The dashboard's ``ops_dashboard._data_freshness`` reader takes
``max(canary_mtime, sidecar_mtime)`` so any cycle that writes the
sidecar credits the source as fresh, regardless of whether new
per-ticker data landed.

Both functions are best-effort — sidecar I/O failures are logged but
never raised; an ingest must NOT fail because the freshness marker
couldn't be written.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SIDECAR_NAME = ".last_check"


def write_last_check_sidecar(
    dir_path: Path,
    *,
    source: str,
    universe_size: int,
    tickers_with_signals: int,
    global_records_seen: int | None = None,
) -> None:
    """Write a ``.last_check`` JSON sidecar marking "ingest ran, no exceptions".

    Args:
        dir_path: Directory under which ``.last_check`` is written.
            Created if missing.
        source: Logical source name (e.g. ``"kalshi_scanner"``,
            ``"insider_flow"``). Surfaces in dashboard freshness rows.
        universe_size: Total tickers/contracts inspected this cycle.
        tickers_with_signals: Subset that produced new data.
        global_records_seen: Optional aggregate record count across the
            run (used by sources that don't have a clean per-ticker
            decomposition).

    Best-effort: catches OSError and logs a warning so a sidecar write
    failure cannot break an otherwise-successful ingest.
    """
    try:
        dir_path.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "checked_at": datetime.now(UTC).isoformat(),
            "source": source,
            "universe_size": universe_size,
            "tickers_with_signals": tickers_with_signals,
        }
        if global_records_seen is not None:
            payload["global_records_seen"] = global_records_seen
        (dir_path / SIDECAR_NAME).write_text(json.dumps(payload, indent=2))
    except OSError as exc:
        logger.warning(
            "Failed to write .last_check sidecar for %s in %s: %s",
            source,
            dir_path,
            exc,
        )


def read_last_check_sidecar(dir_path: Path) -> dict[str, Any] | None:
    """Read a ``.last_check`` sidecar.

    Returns the parsed JSON dict, or ``None`` when the file is absent
    or unparseable. Never raises — the dashboard freshness reader needs
    a graceful-degradation contract because corrupted sidecars
    shouldn't blank the freshness panel.
    """
    sidecar = dir_path / SIDECAR_NAME
    if not sidecar.is_file():
        return None
    try:
        data = json.loads(sidecar.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read .last_check sidecar at %s: %s", sidecar, exc)
        return None
    if not isinstance(data, dict):
        logger.warning(
            ".last_check at %s is not a dict (got %s); ignoring",
            sidecar,
            type(data).__name__,
        )
        return None
    return data
