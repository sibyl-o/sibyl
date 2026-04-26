"""Architect heartbeat — orchestrator-active marker file.

The architect daemon and the legacy ``sibyl supervisor watch`` timer are
both capable of running the supervisor cycle. Until the architect has
been verified in production, both can coexist; this module is the
coordination point so they don't double-run.

On every tick the architect writes a heartbeat JSON. Before each cycle
the supervisor-watch CLI checks the heartbeat: if it's fresh, the timer
invocation exits as a no-op rather than running the cycle a second time.

The marker is a small JSON file (atomic write via ``os.replace``) so it
works across processes / users without needing a lock service.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

HEARTBEAT_FILENAME = "architect_heartbeat.json"
DEFAULT_STALE_AFTER_S = 600.0  # 10 minutes — 2× the default architect tick interval


def heartbeat_path(data_dir: str | os.PathLike[str]) -> Path:
    return Path(data_dir) / HEARTBEAT_FILENAME


def write_heartbeat(
    data_dir: str | os.PathLike[str],
    *,
    tick: int,
    interval_s: float,
    pid: int | None = None,
) -> Path:
    """Atomically write the architect heartbeat.

    Best-effort — a write failure is logged but never raised, so a broken
    heartbeat never breaks the architect tick loop.
    """
    pid = pid if pid is not None else os.getpid()
    payload: dict[str, Any] = {
        "ts": datetime.now(UTC).isoformat(),
        "tick": int(tick),
        "interval_s": float(interval_s),
        "pid": int(pid),
    }
    path = heartbeat_path(data_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 — heartbeat is opportunistic
        logger.warning("architect heartbeat write failed", exc_info=True)
    return path


def read_heartbeat(data_dir: str | os.PathLike[str]) -> dict[str, Any] | None:
    """Read the heartbeat dict, or ``None`` if absent / unreadable."""
    path = heartbeat_path(data_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except Exception:  # noqa: BLE001 — corrupted file is "no heartbeat"
        return None
    if not isinstance(data, dict):
        return None
    return data


def is_active(
    data_dir: str | os.PathLike[str],
    *,
    max_age_s: float = DEFAULT_STALE_AFTER_S,
    now: datetime | None = None,
) -> bool:
    """Is the architect daemon currently driving the cycle?

    Returns True iff the heartbeat exists and was written within
    ``max_age_s`` seconds. Conservative — if the file is unreadable,
    corrupted, or has a future timestamp, returns False so the timer
    keeps doing its job.
    """
    hb = read_heartbeat(data_dir)
    if hb is None:
        return False
    ts_raw = hb.get("ts")
    if not isinstance(ts_raw, str):
        return False
    try:
        ts = datetime.fromisoformat(ts_raw)
    except ValueError:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    now = now if now is not None else datetime.now(UTC)
    age = (now - ts).total_seconds()
    return 0 <= age <= float(max_age_s)
