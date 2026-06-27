#!/usr/bin/env python3
"""Data-quality scan over production input parquet — the non-redundant half of data integrity.

`sibyl-data-freshness-alert` already covers STALENESS. This covers what it doesn't:
**NaN-ratio + anomaly + row-count** on the time-series inputs — i.e. the *silent
input-degradation* class (a fetcher quietly writing NaN-heavy / near-empty / anomalous
data — the #1054-empty-DB / dormant-book / fetcher-fix-needs-reingest pattern), which
staleness checks sail right past.

Staleness and completeness are deliberately **relaxed** here: staleness is freshness's
job (don't double-alert), and calendar-day completeness false-flags business-day equity
data. The verdict is **systemic**: it alerts only when the unhealthy *fraction* of a
store exceeds a threshold, so one delisted/sparse ticker never trips it — a broken
fetcher (many tickers degraded at once) does.

Exits non-zero on a systemic-degradation verdict so systemd flags the run and the
dashboard SYSTEM HEALTH pane surfaces it (same pattern as scripts/daily_reconcile.py).
"""

from __future__ import annotations

import argparse
import json
import logging
from dataclasses import dataclass
from pathlib import Path

from sibyl.monitoring.data_quality import (
    DataQualityConfig,
    DataQualityMonitor,
    QualityReport,
)

logger = logging.getLogger("data_quality_check")
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# (store dir relative to project root, expected bar freq). Staleness/completeness are
# relaxed in _input_config(), so freq only shades the (disabled) completeness calc.
DEFAULT_STORES: list[tuple[str, str]] = [("data/equities/prices", "1d")]


def _input_config() -> DataQualityConfig:
    """Config tuned for the non-redundant signals only (NaN / anomaly / rows).

    Staleness off (freshness owns it); completeness off (business-day false-flags).
    """
    return DataQualityConfig(
        max_staleness_hours=1_000_000.0,  # staleness handled by sibyl-data-freshness-alert
        min_completeness=0.0,  # calendar-day completeness false-flags business-day data
        nan_ratio_threshold=0.30,  # >30% NaN in a column → degraded input
        anomaly_zscore=8.0,  # extreme outliers only (garbage values)
        min_rows=60,  # near-empty parquet = a fetcher wrote ~nothing
    )


def scan_stores(
    stores: list[tuple[str, str]],
    *,
    config: DataQualityConfig | None = None,
    root: Path = PROJECT_ROOT,
) -> list[QualityReport]:
    """Run NaN/anomaly/row checks over every parquet in each store. Missing stores skipped."""
    monitor = DataQualityMonitor(config=config or _input_config())
    reports: list[QualityReport] = []
    for rel, freq in stores:
        d = root / rel
        if not d.is_dir():
            logger.warning("store %s missing — skipped", rel)
            continue
        for pq in sorted(d.rglob("*.parquet")):
            try:
                reports.append(monitor.check_parquet(pq, expected_freq=freq))
            except Exception as exc:  # noqa: BLE001 — one bad file must not abort the scan
                logger.warning("check failed for %s: %s", pq, exc)
    return reports


@dataclass(frozen=True)
class SystemicVerdict:
    total: int
    unhealthy: int
    unhealthy_frac: float
    is_systemic: bool  # True → alert/exit-1
    worst: list[str]  # the worst offenders' "name: issues"


def systemic_verdict(reports: list[QualityReport], *, max_unhealthy_frac: float) -> SystemicVerdict:
    """Systemic verdict: alert only when the unhealthy *fraction* exceeds the threshold.

    Single sparse/delisted tickers never trip it; a broken fetcher (many at once) does.
    Empty store (no reports) is NOT systemic on its own (freshness catches a dead feed).
    """
    total = len(reports)
    bad = [r for r in reports if not r.is_healthy]
    frac = (len(bad) / total) if total else 0.0
    worst = [f"{r.source}: {', '.join(r.issues)}" for r in bad[:8]]
    return SystemicVerdict(
        total=total,
        unhealthy=len(bad),
        unhealthy_frac=round(frac, 4),
        is_systemic=total > 0 and frac > max_unhealthy_frac,
        worst=worst,
    )


def run_once(*, stores: list[tuple[str, str]], max_unhealthy_frac: float) -> int:
    reports = scan_stores(stores)
    v = systemic_verdict(reports, max_unhealthy_frac=max_unhealthy_frac)
    print(
        json.dumps(
            {
                "stores": [s[0] for s in stores],
                "checked": v.total,
                "unhealthy": v.unhealthy,
                "unhealthy_frac": v.unhealthy_frac,
                "threshold": max_unhealthy_frac,
                "systemic_degradation": v.is_systemic,
                "worst": v.worst,
            },
            indent=2,
        )
    )
    
    # Enforce data quality using StrategyKillSwitch
    # (creates/clears data/kill_switches/data_quality.halted).
    try:
        from sibyl.monitoring.strategy_kill_switch import clear_halt, halt_file

        if v.is_systemic:
            halt_file(
                "data_quality",
                f"systemic degradation: {v.unhealthy}/{v.total} ({v.unhealthy_frac*100:.1f}%) > threshold",
            )
        else:
            # Auto-clear once the store health is back below threshold so
            # training/live routing can resume without manual intervention.
            clear_halt("data_quality", reason="systemic_data_quality_recovered")
    except Exception as exc:
        logger.warning("failed to write data_quality halt file: %s", exc)

    if v.is_systemic:
        logger.error(
            "SYSTEMIC data degradation: %d/%d (%.1f%%) unhealthy > %.1f%% threshold",
            v.unhealthy,
            v.total,
            v.unhealthy_frac * 100,
            max_unhealthy_frac * 100,
        )
        return 1
    logger.info("data-quality scan OK: %d/%d unhealthy (≤ threshold)", v.unhealthy, v.total)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="data_quality_check", description=__doc__)
    p.add_argument("--once", action="store_true", help="Run a single scan and exit.")
    p.add_argument(
        "--data-dir",
        action="append",
        metavar="DIR:FREQ",
        help="Store to scan as 'relative/dir:freq' (repeatable). Defaults to equities prices.",
    )
    p.add_argument(
        "--max-unhealthy-frac",
        type=float,
        default=0.05,
        help="Systemic alert threshold: fraction of a store unhealthy (default 0.05 = 5%%).",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    if args.data_dir:
        stores = []
        for spec in args.data_dir:
            rel, _, freq = spec.partition(":")
            stores.append((rel, freq or "1d"))
    else:
        stores = DEFAULT_STORES
    return run_once(stores=stores, max_unhealthy_frac=args.max_unhealthy_frac)


if __name__ == "__main__":
    raise SystemExit(main())
