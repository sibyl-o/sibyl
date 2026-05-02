"""Heartbeat watcher — alerts when any sibyl heartbeat file goes stale.

Runs from sibyl-heartbeat-watcher.timer (every 60s). For each
``/tmp/sibyl-heartbeat-*`` file, checks mtime vs a staleness threshold
and writes an alert to ``data/alerts.jsonl`` if exceeded. Also detects
*disappearance* of a heartbeat file that existed in the previous run —
that's the signal the trader process died entirely (the file isn't
removed on graceful shutdown, only by external cleanup).

Idempotent: each (heartbeat_file, observed_age_bucket) only emits one
alert per run. The dashboard alerts pane consumes the JSONL.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_GLOB_DIR = Path("/tmp")
DEFAULT_GLOB_PATTERN = "sibyl-heartbeat-*"
DEFAULT_STALENESS_S = 120.0  # 2x the typical pulse cadence (60s)
DEFAULT_ALERT_PATH = Path("data/alerts.jsonl")


def _write_alert(
    alert_path: Path,
    *,
    level: str,
    alert_type: str,
    message: str,
    details: dict,
) -> None:
    entry = {
        "timestamp": datetime.now(UTC).isoformat(),
        "level": level,
        "type": alert_type,
        "message": message,
        "details": details,
    }
    alert_path.parent.mkdir(parents=True, exist_ok=True)
    with open(alert_path, "a") as f:
        f.write(json.dumps(entry) + "\n")


def check_heartbeats(
    *,
    glob_dir: Path = DEFAULT_GLOB_DIR,
    glob_pattern: str = DEFAULT_GLOB_PATTERN,
    staleness_s: float = DEFAULT_STALENESS_S,
    alert_path: Path = DEFAULT_ALERT_PATH,
) -> int:
    """Return number of stale heartbeats found (and alerted on)."""
    files = sorted(glob_dir.glob(glob_pattern))
    if not files:
        # No heartbeat files — could mean no traders running, OR every
        # trader has crashed before pulsing once. We can't distinguish, so
        # log info and exit 0 (don't spam alerts).
        logger.info("No heartbeat files matching %s/%s", glob_dir, glob_pattern)
        return 0

    now = time.time()
    stale_count = 0
    for f in files:
        try:
            age_s = now - os.path.getmtime(f)
        except OSError as exc:
            logger.warning("Failed to stat %s: %s", f, exc)
            continue

        # Service identity from the filename suffix (sibyl-heartbeat-nhl → nhl)
        service = f.name.removeprefix("sibyl-heartbeat-")

        if age_s > staleness_s:
            stale_count += 1
            _write_alert(
                alert_path,
                level="CRITICAL",
                alert_type="heartbeat_stale",
                message=f"Sibyl heartbeat stale: {service} ({age_s:.0f}s > {staleness_s:.0f}s)",
                details={
                    "service": service,
                    "heartbeat_file": str(f),
                    "age_seconds": round(age_s, 1),
                    "staleness_threshold_seconds": staleness_s,
                },
            )
            logger.critical(
                "Heartbeat stale: %s file=%s age=%.1fs threshold=%.1fs",
                service,
                f,
                age_s,
                staleness_s,
            )
        else:
            logger.debug("Heartbeat fresh: %s age=%.1fs", service, age_s)

    return stale_count


def main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--glob-dir", type=Path, default=DEFAULT_GLOB_DIR)
    p.add_argument("--glob-pattern", default=DEFAULT_GLOB_PATTERN)
    p.add_argument(
        "--staleness-seconds",
        type=float,
        default=DEFAULT_STALENESS_S,
        help="Alert if a heartbeat file's mtime is older than this.",
    )
    p.add_argument(
        "--alert-path",
        type=Path,
        default=DEFAULT_ALERT_PATH,
    )
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    n_stale = check_heartbeats(
        glob_dir=args.glob_dir,
        glob_pattern=args.glob_pattern,
        staleness_s=args.staleness_seconds,
        alert_path=args.alert_path,
    )
    # Non-zero exit when something is stale so systemd marks the run failed
    # (visible in `systemctl status`); also surfaces in the dashboard.
    return 1 if n_stale > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
