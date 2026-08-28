#!/usr/bin/env python3
"""Per-domain ingest health audit (task #68, follow-on to #309 + #304).

Reports per-source mtime stats + sample NaN-rate per column from each
domain's parquet store. Catches the **stale-parquet-survived-a-fetcher-
fix** class of bug encoded in
``feedback_fetcher_fix_requires_reingest.md`` — 2026-05-21's PR #304
fixed FMP field migration in ``compute_signals`` but the trainer kept
seeing 100% NaN for ``fmp_roe_ttm`` because the parquet store predated
the fix and no one had re-ingested.

This script makes that drift visible at the ingest layer, ahead of the
next trainer-time discovery.

Output:
  - stdout: human-readable table per domain
  - --json <path>: machine-readable artifact (JSON dict
    {domain: {source: {n_files, oldest_age_d, newest_age_d, sample_nan_rate}}})

Usage::

    uv run python scripts/check_ingest_health.py
    uv run python scripts/check_ingest_health.py --json data/ingest_health.json
    uv run python scripts/check_ingest_health.py --domain equities --stale-days 14
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Domains laid out as data/<domain>/<source>/<ticker>.parquet OR
# data/<domain>/<source>.parquet (flat). The audit handles both.
DOMAINS = ("equities", "crypto", "nfl", "mlb", "nhl", "weather", "economics", "futures")


def _enumerate_sources(domain_dir: Path) -> dict[str, list[Path]]:
    """Return {source: [parquet_paths]} for one domain.

    Two layouts handled:
      - data/<domain>/<source>/*.parquet  (per-ticker, e.g. equities)
      - data/<domain>/<source>.parquet    (flat, e.g. ff5_mom_daily)
    """
    sources: dict[str, list[Path]] = {}
    if not domain_dir.is_dir():
        return sources
    for entry in sorted(domain_dir.iterdir()):
        if entry.is_dir():
            files = sorted(entry.glob("*.parquet"))
            if files:
                sources[entry.name] = files
        elif entry.suffix == ".parquet":
            sources[entry.stem] = [entry]
    return sources


def _sample_nan_rate(parquet_path: Path) -> dict[str, float]:
    """Read one parquet, return {col: nan_rate}. Used as a sampling
    heuristic — for per-ticker dirs we read one ticker (the newest), not
    every file, because 400+ files × 7 domains × 40 sources = 100k+
    reads otherwise.

    Returns {} on any parquet read failure (best-effort).
    """
    try:
        import pandas as pd

        df = pd.read_parquet(parquet_path)
    except Exception as exc:  # noqa: BLE001
        logger.debug("read failed: %s (%s)", parquet_path, exc)
        return {}
    if df.empty:
        return {}
    return {col: float(df[col].isna().mean()) for col in df.columns}


def _summarize_source(
    source: str,
    files: list[Path],
    *,
    stale_days: float,
    now_ts: float,
) -> dict[str, Any]:
    """Build a per-source summary dict — file count, mtime range,
    sample-file NaN rates from the newest file (or only file in
    flat-layout case).
    """
    mtimes = [f.stat().st_mtime for f in files]
    oldest_ts = min(mtimes)
    newest_ts = max(mtimes)
    oldest_age_d = (now_ts - oldest_ts) / 86400.0
    newest_age_d = (now_ts - newest_ts) / 86400.0

    # Sample the newest file — it most likely reflects the current
    # fetcher's output. Flag features with NaN ≥50% (matches the
    # trainer's drop threshold) so the table highlights what would get
    # pruned downstream.
    newest_file = max(files, key=lambda f: f.stat().st_mtime)
    sample_nan = _sample_nan_rate(newest_file)
    high_nan_cols = sorted(
        [(c, r) for c, r in sample_nan.items() if r >= 0.5],
        key=lambda x: -x[1],
    )

    try:
        sample_path_display = str(newest_file.relative_to(PROJECT_ROOT))
    except ValueError:
        # File is outside the project root — tests using tmp_path, or
        # operator running with a custom data dir. Fall back to abspath;
        # the table consumer doesn't care about format.
        sample_path_display = str(newest_file)

    return {
        "n_files": len(files),
        "oldest_age_d": round(oldest_age_d, 1),
        "newest_age_d": round(newest_age_d, 1),
        "stale": oldest_age_d > stale_days,
        "stale_fraction": (
            sum(1 for t in mtimes if (now_ts - t) / 86400.0 > stale_days) / len(mtimes)
        ),
        "sample_file": sample_path_display,
        "sample_n_cols": len(sample_nan),
        "sample_high_nan": [{"col": c, "nan_rate": r} for c, r in high_nan_cols[:5]],
    }


def audit(
    *,
    domains: Iterable[str] = DOMAINS,
    stale_days: float = 14.0,
    project_root: Path = PROJECT_ROOT,
) -> dict[str, Any]:
    """Run the audit + return {domain: {source: summary}}."""
    now_ts = time.time()
    report: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "stale_days_threshold": stale_days,
        "domains": {},
    }

    for domain in domains:
        domain_dir = project_root / "data" / domain
        sources = _enumerate_sources(domain_dir)
        domain_summary: dict[str, Any] = {}
        for source, files in sources.items():
            domain_summary[source] = _summarize_source(
                source, files, stale_days=stale_days, now_ts=now_ts
            )
        report["domains"][domain] = domain_summary
    return report


def _print_table(report: dict[str, Any]) -> None:
    """Human-readable per-domain table to stdout."""
    print(
        f"=== Ingest health audit "
        f"(stale > {report['stale_days_threshold']:.0f} days, "
        f"generated {report['generated_at']}) ==="
    )
    for domain, sources in report["domains"].items():
        if not sources:
            continue
        print(f"\n--- {domain} ---")
        print(
            f"  {'source':<25s} {'n_files':>7} {'oldest':>7} {'newest':>7} "
            f"{'stale%':>7} {'flag':>6}"
        )
        for src, s in sorted(sources.items()):
            flag = "STALE" if s["stale"] else "ok"
            stale_pct = f"{s['stale_fraction'] * 100:.0f}%"
            print(
                f"  {src:<25s} {s['n_files']:>7d} {s['oldest_age_d']:>6.1f}d "
                f"{s['newest_age_d']:>6.1f}d {stale_pct:>7s} {flag:>6}"
            )
            if s["sample_high_nan"]:
                cols = ", ".join(
                    f"{c['col']}:{c['nan_rate'] * 100:.0f}%"
                    for c in s["sample_high_nan"][:3]
                )
                print(f"    ↳ ≥50% NaN cols: {cols}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--domain",
        type=str,
        action="append",
        help=f"Restrict audit to specific domain(s). Default: all {DOMAINS}.",
    )
    parser.add_argument(
        "--stale-days",
        type=float,
        default=14.0,
        help="Age threshold (days) above which a parquet is flagged stale (default: 14).",
    )
    parser.add_argument(
        "--json",
        type=str,
        default=None,
        help="If set, write the machine-readable JSON to this path.",
    )
    args = parser.parse_args(argv)

    domains = args.domain or DOMAINS
    report = audit(domains=domains, stale_days=args.stale_days)
    _print_table(report)

    if args.json:
        out_path = Path(args.json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, default=str))
        print(f"\n→ wrote machine-readable report to {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
