"""Atomic domain pause requests; deliberately independent of risk kill switches.

A write requests a state. A per-process acknowledgment only describes that
process's observed revision and cancellation result, never fleet-wide success.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

CONTROL_DOMAINS = frozenset(
    {"nfl", "nhl", "mlb", "crypto", "economics", "weather", "equities", "futures"}
)
DEFAULT_CONTROL_DIR = "data/domain_controls"


def control_directory() -> Path:
    """Shared writer/reader location; use an absolute env path across working dirs."""
    return Path(os.environ.get("SIBYL_SUPERVISOR_CONTROL_DIR", DEFAULT_CONTROL_DIR))


def _domain_path(directory: str | Path | None, domain: str) -> Path:
    if domain not in CONTROL_DOMAINS:
        raise ValueError(f"Unknown control domain: {domain!r}")
    return (Path(directory) if directory is not None else control_directory()) / f"{domain}.json"


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(payload, stream, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def request_pause(
    domain: str, paused: bool, *, reason: str, directory: str | Path | None = None
) -> dict[str, Any]:
    """Persist the requested state; last atomic writer wins within one domain."""
    path = _domain_path(directory, domain)
    if type(paused) is not bool:
        raise ValueError("paused must be a boolean")
    request = {
        "schema_version": 1,
        "domain": domain,
        "paused": paused,
        "revision": uuid.uuid4().hex,
        "reason": reason,
        "requested_at": datetime.now(UTC).isoformat(),
    }
    _atomic_write(path, request)
    return request


def read_request(domain: str, *, directory: str | Path | None = None) -> dict[str, Any] | None:
    """Return a validated request. Invalid/unreadable control state raises."""
    path = _domain_path(directory, domain)
    try:
        request = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if (
        not isinstance(request, dict)
        or type(request.get("schema_version")) is not int
        or request.get("schema_version") != 1
        or request.get("domain") != domain
        or type(request.get("paused")) is not bool
        or not isinstance(request.get("revision"), str)
        or not request["revision"]
    ):
        raise ValueError(f"Invalid supervisory control for {domain}")
    return request


def acknowledge(
    request: dict[str, Any],
    *,
    cancelled: bool,
    directory: str | Path | None = None,
) -> None:
    """Record this process's observation, including unresolved resting orders."""
    domain = request["domain"]
    domain_path = _domain_path(directory, domain)
    _atomic_write(
        domain_path.parent / "acks" / f"{domain}-{os.getpid()}.json",
        {
            "schema_version": 1,
            "domain": domain,
            "revision": request["revision"],
            "pid": os.getpid(),
            "paused": request["paused"],
            "status": "applied" if cancelled else "cancellation_pending",
            "observed_at": datetime.now(UTC).isoformat(),
        },
    )
