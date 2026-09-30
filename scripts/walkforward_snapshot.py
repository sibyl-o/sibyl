"""Weekly walk-forward snapshot of each PerModelTracker file.

Reads each PerModelTracker persistence file in ``data/per_model_tracker/`` and appends
the current Brier, accuracy and Beta-posterior mean to a time series in
``data/walkforward/``. multidomain_correlation_snapshot.py and correlation_stress_check.py
glob those files and label each series by its file stem (#2422). Nothing in ``src/``
reads them.

Each tracker file is ONE book's (``<domains>@<kind>.<basename>.<digest>.json``,
#2165 c): a process's tracker counts only its own settlements. Each DOMAIN of a book is
its own series, ``<domain>@<book>.json``, and each entry names its domain and, in
``scope``, its book: a ``checkpoint book`` or a ``config book``. A tracker without a book
key (``<domains>.json``) is a pre-#2165 (c) per-domain file, frozen once its writers
moved to per-book files: its series keeps the per-domain name, scoped ``legacy
per-domain file (frozen)``. A book key of any other shape is skipped, never labelled
by a guess.

A tracker file older than its series' last write has not changed since the previous
snapshot, and appending it would add a flat week that looks live: it is skipped, and
the log names it and its mtime.

Run via ``deploy/systemd/sibyl-walkforward-snapshot.timer`` (Sunday 00:00 UTC weekly).
Idempotent: a week already recorded in a series is not appended again.

Why not invoke ``WalkForwardLiveBacktester``: that class replays historical data
through the production pipeline (slow, requires historical OHLCV parquet files,
crypto-shaped). "How is the live model doing this week vs last week" is precisely what
PerModelTracker accumulates from the settlement bus; snapshotting it gives that signal
at near-zero cost.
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


#: The book kinds the settlement factory writes (``cli/factory.py`` ``_book_key``).
_BOOK_KINDS = {"ckpt": "checkpoint book", "cfg": "config book"}
_LEGACY_SCOPE = "legacy per-domain file (frozen)"


def _scope(tracker_path: Path) -> tuple[str, str | None] | None:
    """(scope label, book key or None for a legacy per-domain file), or None when the
    file's book key is not one this script knows."""
    _, sep, book = tracker_path.stem.partition("@")
    if not sep:
        return _LEGACY_SCOPE, None
    label = _BOOK_KINDS.get(book.partition(".")[0])
    return (f"{label}: {book}", book) if label else None


def snapshot_one(tracker_path: Path, output_dir: Path, *, week: str) -> dict[str, int]:
    """Append a weekly observation per domain found in tracker_path.

    Returns ``{domain: 1 if appended else 0}`` so the caller can log
    coverage.
    """
    scoped = _scope(tracker_path)
    if scoped is None:
        logger.warning("Skipped %s: an unrecognised book key (not labelled)", tracker_path)
        return {}
    scope, book = scoped
    try:
        data = json.loads(tracker_path.read_text())
    except Exception:
        logger.exception("Failed to read tracker %s", tracker_path)
        return {}
    tracker_mtime = tracker_path.stat().st_mtime

    appended: dict[str, int] = {}
    domains = data.get("domains", {})
    for domain, m in domains.items():
        n = int(m.get("n_predictions", 0))
        if n == 0:
            continue
        # One series per DOMAIN of a book (a multi-domain book has one tracker file).
        out_path = output_dir / (f"{domain}@{book}.json" if book else f"{domain}.json")
        # Strictly older: file mtimes are clock-coarse, and an equal one is the same
        # week's write, which the week check below already handles.
        if out_path.exists() and tracker_mtime < out_path.stat().st_mtime:
            logger.info(
                "Skipped %s for %s: not modified since the last snapshot of %s (tracker mtime %s)",
                tracker_path,
                domain,
                out_path.name,
                datetime.fromtimestamp(tracker_mtime, UTC).isoformat(),
            )
            appended[domain] = 0
            continue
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
                "domain": domain,
                "scope": scope,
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

    total_appended = 0
    total_skipped = 0
    for tracker_file in sorted(args.tracker_dir.glob("*.json")):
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
