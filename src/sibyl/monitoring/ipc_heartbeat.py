"""Read-only aggregate-role heartbeat diagnostics; never constructs DXBridge.

Freshness follows DXBridge.check_dx_alive: finite positive TTL, aware timestamp,
and 0 <= age < TTL. A role timestamp does not identify a particular book/owner.
"""

from __future__ import annotations

import json
import math
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.ipc.bridge import _parse_iso

PEERS = ("dx_last_seen", "sibyl_last_seen")


def peer_status(value: Any, max_age_s: float, *, now: datetime) -> dict[str, Any]:
    result: dict[str, Any] = {"timestamp": value, "state": "invalid", "age_seconds": None}
    try:
        if isinstance(max_age_s, bool) or not math.isfinite(max_age_s) or max_age_s <= 0:
            raise ValueError("TTL must be finite and positive")
        if value is None:
            result["state"] = "missing"
            return result
        if not isinstance(value, str):
            raise ValueError("timestamp must be a string")
        seen = _parse_iso(value)
        if seen.tzinfo is None or seen.utcoffset() is None:
            raise ValueError("timestamp must include timezone")
        age = (now - seen).total_seconds()
        if not math.isfinite(age):
            raise ValueError("nonfinite age")
        result["age_seconds"] = age
        result["state"] = "future" if age < 0 else "fresh" if age < max_age_s else "stale"
    except (TypeError, ValueError, OverflowError) as exc:
        result["error"] = str(exc)
    return result


def read_heartbeat_status(
    path: Path, max_age_s: float, *, now: datetime | None = None
) -> dict[str, Any]:
    """Bounded no-follow snapshot read, with no mkdir/chmod/cleanup/write effects."""
    now = now or datetime.now(UTC)
    data: dict[str, Any] = {}
    state = "ok"
    error = None
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("heartbeat must be a regular file")
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("heartbeat must be a regular file")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(65537)
            if len(raw) > 65536:
                raise ValueError("heartbeat exceeds 64KiB")
            payload = json.loads(raw)
        finally:
            os.close(fd)
        if not isinstance(payload, dict) or any(
            payload.get(key) is not None and not isinstance(payload[key], str)
            for key in (*PEERS, "correlation_id")
        ):
            raise ValueError("malformed heartbeat fields")
        data = payload
    except FileNotFoundError:
        state = "missing"
    except (OSError, TypeError, ValueError) as exc:
        state, error = "invalid", str(exc)
    peers = {key: peer_status(data.get(key), max_age_s, now=now) for key in PEERS}
    if state == "invalid":
        peers = {key: {**value, "state": "invalid", "error": error} for key, value in peers.items()}
    return {"state": state, "error": error, "scope": "aggregate_roles", "peers": peers}


def main() -> None:
    """Shell monitor adapter: a successful probe prints one diagnostic line."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("max_age_s", type=float)
    args = parser.parse_args()
    snapshot = read_heartbeat_status(args.path, args.max_age_s)
    peer = snapshot["peers"]["sibyl_last_seen"]
    state = peer["state"]
    age = peer["age_seconds"]
    detail = f" age={age:.1f}s" if age is not None else ""
    if peer.get("error"):
        detail += f" ({peer['error']})"
    print(f"{state}{detail}")


if __name__ == "__main__":
    main()
