"""VPIN nightly toxicity rollup.

Reads the last 24h of LOB parquet snapshots from ``data/lob/{venue}/``,
feeds trade ticks into ``VPINEstimator`` per venue, and appends a
per-venue summary row to ``data/vpin_nightly/rolling.jsonl``.

Output schema (one JSON object per line):

    {"date": "YYYY-MM-DD", "venue": "<name>", "mean_vpin": float,
     "max_vpin": float, "toxic_windows_count": int, "n_ticks": int}

A window is flagged "toxic" if VPIN > ``VPINConfig.toxicity_threshold``
after a new bucket completes. Missing parquet dirs are skipped.

Usage::

    uv run python scripts/vpin_nightly.py run

Exit codes:
    0 — success (even if no venues had data)
    1 — unexpected error
"""

from __future__ import annotations

import json
import logging
import math
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import typer

logger = logging.getLogger(__name__)

app = typer.Typer(help="VPIN nightly toxicity rollup", no_args_is_help=True)


@app.callback()
def _root() -> None:
    """VPIN nightly toxicity rollup — see module docstring."""


def _data_dir() -> Path:
    """Resolve the root data directory, honoring SIBYL_DATA_DIR."""
    return Path(os.environ.get("SIBYL_DATA_DIR", "data"))


def _iter_recent_ticks(venue_dir: Path, cutoff: datetime) -> list[dict[str, Any]]:
    """Read parquet files in venue_dir modified after cutoff.

    Returns a flat list of tick dicts with keys at least among
    {price, volume, side, ts}. Tolerates varied schemas.
    """
    try:
        import pyarrow.parquet as pq  # noqa: F401
    except ImportError:
        logger.warning("pyarrow not available; cannot read LOB parquets")
        return []

    import pyarrow.parquet as pq

    ticks: list[dict[str, Any]] = []
    files = sorted(venue_dir.glob("*.parquet"))
    if not files:
        files = sorted(venue_dir.rglob("*.parquet"))
    cutoff_ts = cutoff.timestamp()
    for path in files:
        try:
            # Cheap staleness filter: file mtime
            if path.stat().st_mtime < cutoff_ts:
                continue
            table = pq.read_table(path)
            rows = table.to_pylist()
        except Exception as exc:  # noqa: BLE001
            logger.warning("failed to read %s: %s", path, exc)
            continue
        ticks.extend(rows)
    return ticks


def _tick_to_update(row: dict[str, Any]) -> tuple[int, int, str] | None:
    """Best-effort extract (price_cents, volume, side) from a parquet row.

    Recognizes these field names:
      price: price, px, last_price, trade_price, mid_price
      volume: volume, qty, size, quantity
      side: side, aggressor, taker_side
    """
    price = None
    for key in ("price_cents", "price", "px", "last_price", "trade_price", "mid_price", "mid"):
        if key in row and row[key] is not None:
            price = row[key]
            break
    volume = None
    for key in ("volume", "qty", "size", "quantity"):
        if key in row and row[key] is not None:
            volume = row[key]
            break
    side = ""
    for key in ("side", "aggressor", "taker_side"):
        if key in row and row[key] is not None:
            side = str(row[key]).lower()
            break

    if price is None or volume is None:
        return None

    try:
        price_cents = int(float(price) * 100) if key not in ("price_cents",) else int(price)
        volume_int = int(float(volume))
    except (TypeError, ValueError):
        return None
    if volume_int <= 0:
        return None
    # Normalize side to buy/sell
    if side.startswith("b") or side in ("1", "long"):
        side = "buy"
    elif side.startswith("s") or side in ("-1", "short"):
        side = "sell"
    else:
        side = ""
    return price_cents, volume_int, side


def _rollup_venue(ticks: list[dict[str, Any]]) -> dict[str, Any]:
    """Run VPINEstimator over ticks and return summary."""
    from sibyl.risk.vpin_gate import VPINConfig, VPINEstimator

    config = VPINConfig()
    estimator = VPINEstimator(config=config, classification="tick")

    vpin_series: list[float] = []
    toxic_windows = 0
    n_used = 0
    for row in ticks:
        parsed = _tick_to_update(row)
        if parsed is None:
            continue
        price_cents, volume, side = parsed
        prev_n_buckets = len(estimator._buckets)  # noqa: SLF001
        estimator.update(price_cents=price_cents, volume=volume, side=side)
        n_used += 1
        # Sample VPIN when a bucket completes
        if len(estimator._buckets) > prev_n_buckets:  # noqa: SLF001
            v = estimator.vpin
            if not math.isnan(v):
                vpin_series.append(v)
                if v >= config.toxicity_threshold:
                    toxic_windows += 1

    mean_vpin = float(sum(vpin_series) / len(vpin_series)) if vpin_series else float("nan")
    max_vpin = float(max(vpin_series)) if vpin_series else float("nan")
    return {
        "mean_vpin": mean_vpin,
        "max_vpin": max_vpin,
        "toxic_windows_count": toxic_windows,
        "n_ticks": n_used,
    }


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # NaNs aren't valid JSON; normalize
    clean = {k: (None if isinstance(v, float) and math.isnan(v) else v) for k, v in record.items()}
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(clean) + "\n")


def run_nightly(
    *,
    data_dir: Path | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Run the VPIN nightly rollup across every venue directory.

    Returns the list of per-venue summary records written.
    """
    data_dir = data_dir or _data_dir()
    lob_root = data_dir / "lob"
    output = data_dir / "vpin_nightly" / "rolling.jsonl"

    now = now or datetime.now(UTC)
    cutoff = now - timedelta(hours=24)
    date_str = now.strftime("%Y-%m-%d")

    if not lob_root.exists():
        logger.warning("No LOB data directory at %s; nothing to do", lob_root)
        return []

    summaries: list[dict[str, Any]] = []
    for venue_dir in sorted(p for p in lob_root.iterdir() if p.is_dir()):
        venue = venue_dir.name
        ticks = _iter_recent_ticks(venue_dir, cutoff)
        if not ticks:
            logger.info("no recent LOB data for venue=%s", venue)
            continue
        summary = _rollup_venue(ticks)
        record = {"date": date_str, "venue": venue, **summary}
        _append_jsonl(output, record)
        summaries.append(record)
        logger.info(
            "vpin nightly venue=%s mean=%.3f max=%.3f toxic=%d",
            venue,
            summary["mean_vpin"] if not math.isnan(summary["mean_vpin"]) else -1.0,
            summary["max_vpin"] if not math.isnan(summary["max_vpin"]) else -1.0,
            summary["toxic_windows_count"],
        )
    return summaries


@app.command("run")
def run() -> None:
    """Execute the nightly rollup."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        run_nightly()
    except Exception:
        logger.exception("vpin_nightly failed")
        sys.exit(1)


if __name__ == "__main__":
    app()
