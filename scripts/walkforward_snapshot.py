"""Weekly per-domain walk-forward snapshot for the dashboard.

Reads each PerModelTracker persistence file in
``data/per_model_tracker/`` and writes a per-domain time-series JSON
to ``data/walkforward/<domain>.json`` with the current weekly Brier,
accuracy, and Beta-posterior mean. The dashboard reads those files
to render a "weekly Brier per domain" panel.

Run via ``deploy/systemd/sibyl-walkforward-snapshot.timer`` (Sunday
00:00 UTC weekly). Idempotent: appends a single weekly observation
per domain, skipping the run if this week's snapshot already exists.

Why not invoke ``WalkForwardLiveBacktester``: that class replays
historical data through the production pipeline (slow, requires
historical OHLCV parquet files, crypto-shaped). What the dashboard
actually needs is "how is the live model doing this week vs last
week" — which is precisely what PerModelTracker accumulates from
the settlement bus. Snapshotting that periodically gives the same
signal at near-zero cost.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_TRACKER_DIR = Path("data/per_model_tracker")
DEFAULT_OUTPUT_DIR = Path("data/walkforward")


def _iso_week(dt: datetime) -> str:
    """ISO week label like '2026-W18'."""
    yr, wk, _ = dt.isocalendar()
    return f"{yr}-W{wk:02d}"


def snapshot_one(tracker_path: Path, output_dir: Path, *, week: str) -> dict[str, int]:
    """Append a weekly observation per domain found in tracker_path.

    Returns ``{domain: 1 if appended else 0}`` so the caller can log
    coverage.
    """
    try:
        data = json.loads(tracker_path.read_text())
    except Exception:
        logger.exception("Failed to read tracker %s", tracker_path)
        return {}

    return snapshot_state(data, output_dir, week=week)


def snapshot_state(data: dict, output_dir: Path, *, week: str) -> dict[str, int]:
    """Snapshot a committed tracker owner without depending on a JSON mirror."""
    appended: dict[str, int] = {}
    domains = data.get("domains", {})
    for domain, m in domains.items():
        n = int(m.get("n_predictions", 0))
        if n == 0:
            continue
        out_path = output_dir / f"{domain}.json"
        history = _load_history(out_path)
        # Skip if this week is already recorded (idempotent)
        if any(entry.get("week") == week for entry in history):
            appended[domain] = 0
            continue
        brier = float(m.get("brier_sum", 0.0)) / n if n > 0 else None
        accuracy = float(m.get("n_correct", 0)) / n if n > 0 else None
        alpha = float(m.get("alpha", 0))
        beta = float(m.get("beta", 0))
        beta_mean = alpha / (alpha + beta) if (alpha + beta) > 0 else None
        history.append(
            {
                "week": week,
                "as_of": datetime.now(UTC).isoformat(),
                "n_predictions": n,
                "brier": brier,
                "accuracy": accuracy,
                "beta_posterior_mean": beta_mean,
                "realized_pnl_cents": int(m.get("realized_pnl_cents", 0)),
            }
        )
        # Cap history at 104 weeks (~2 years) to keep file size bounded
        history = history[-104:]
        output_dir.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(history, indent=2))
        appended[domain] = 1
    return appended


def _load_history(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
        if isinstance(data, list):
            return data
    except Exception:  # noqa: BLE001 — corrupt history file shouldn't abort
        logger.warning("Could not parse %s; starting fresh", path)
    return []


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--tracker-dir", type=Path, default=DEFAULT_TRACKER_DIR)
    p.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    p.add_argument(
        "--week",
        type=str,
        default=None,
        help="ISO week label (default: current week)",
    )
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    week = args.week or _iso_week(datetime.now(UTC))

    if not args.tracker_dir.exists():
        logger.info("No tracker dir at %s — nothing to snapshot", args.tracker_dir)
        return 0

    from sibyl.learning.local_effect_store import LocalEffectStore

    try:
        owners = LocalEffectStore.inspect_owners(args.tracker_dir / "effects.sqlite")
    except Exception:
        logger.exception("Cannot read managed tracker claims; refusing stale JSON fallback")
        return 1
    managed = {Path(row["legacy_path"]).resolve(): row for row in owners.values()}
    inputs = set(p.resolve() for p in args.tracker_dir.glob("*.json")) | set(managed)
    total_appended = 0
    total_skipped = 0
    held = False
    for tracker_file in sorted(inputs):
        if tracker_file in managed:
            row = managed[tracker_file]
            if row["state"] is None:
                logger.error(
                    "Managed tracker %s held_baseline_required; no JSON fallback", tracker_file
                )
                held = True
                continue
            result = snapshot_state(row["state"], args.output_dir, week=week)
        else:
            result = snapshot_one(tracker_file, args.output_dir, week=week)
        for domain, n in result.items():
            if n:
                total_appended += 1
                logger.info("Appended %s week %s from %s", domain, week, tracker_file.name)
            else:
                total_skipped += 1
                logger.debug("Skipped %s week %s (already recorded)", domain, week)
    logger.info(
        "walkforward_snapshot complete: appended=%d skipped=%d week=%s",
        total_appended,
        total_skipped,
        week,
    )
    return 1 if held else 0


if __name__ == "__main__":
    sys.exit(main())
