"""Cross-process holds for the dashboard's one-at-a-time actions (PR-S).

A hold is a named record of when an action was last attempted. It is kept in a file
beside the dashboard's state (``<data>/dashboard_holds/<name>.json``) and read and
changed only under an exclusive ``fcntl`` lock, so the check and the claim are one step
for every process (uvicorn workers, a second dashboard) as well as for every request in
one event loop. The dashboard runs as one uvicorn process today (no ``--workers`` in its
ExecStart); with the lock, that is not what the gate rests on.

The clock is the wall clock, not ``time.monotonic``: the file outlives a reboot, and a
monotonic clock restarts at one. A hold dated in the future (the clock stepped back) or
an unreadable record is treated as expired rather than as a hold that never ends.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)


def holds_dir() -> Path:
    """``<data>/dashboard_holds``: ``SIBYL_DATA_DIR`` when set, else the repo's ``data/``."""
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    base = Path(env) if env else Path(__file__).resolve().parents[3] / "data"
    return base / "dashboard_holds"


def clock() -> float:
    """Wall-clock seconds (a test pins it)."""
    return time.time()


@contextmanager
def _locked() -> Iterator[Path]:
    directory = holds_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / ".lock", "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield directory
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _read(path: Path) -> float | None:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except ValueError:
        logger.warning("action hold %s is unreadable; treated as expired", path.name)
        return None
    since = data.get("since") if isinstance(data, dict) else None
    return float(since) if isinstance(since, int | float) else None


def _write(path: Path, since: float) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"since": since}))
    tmp.replace(path)


def claim(name: str, hold_s: float) -> tuple[float | None, float]:
    """Claim hold ``name`` for ``hold_s`` seconds.

    Returns ``(age, 0.0)`` while another attempt holds it (``age`` seconds ago), or
    ``(None, token)`` once this call has claimed it; ``token`` names this claim for
    :func:`release`. Raises ``OSError`` if the hold cannot be read or written."""
    with _locked() as directory:
        path = directory / f"{name}.json"
        now = clock()
        since = _read(path)
        if since is not None and 0 <= now - since < hold_s:
            return now - since, 0.0
        _write(path, now)
        return None, now


def renew(name: str) -> float:
    """Restart hold ``name`` from now (the attempt itself) and return the new token."""
    with _locked() as directory:
        now = clock()
        _write(directory / f"{name}.json", now)
        return now


def release(name: str, token: float) -> None:
    """Drop hold ``name`` if it is still the claim ``token`` names, never another's."""
    with _locked() as directory:
        path = directory / f"{name}.json"
        if _read(path) == token:
            path.unlink(missing_ok=True)
