"""Weekly multi-domain portfolio correlation snapshot.

Reads ``data/walkforward/<domain>.json`` (produced by
``scripts/walkforward_snapshot.py``) and computes:

  * Per-week PnL deltas per domain (this week minus last week's
    realized_pnl_cents).
  * Pairwise correlation matrix over the trailing N-week window.
  * Diversification ratio = ``sum(|w_i| * sigma_i) / sigma_portfolio``
    on the equal-weighted portfolio. >1 indicates real diversification;
    closer to 1 means the domains move together (concentration).

Writes ``data/multidomain/correlation_<week>.json``. Nothing reads it: no dashboard
panel and nothing in ``src/``. It keys a series by the file stem, so since #2165 (c)
each book is its own "domain" here (#2422 names the fix and its trigger).

Why this instead of ``MultiDomainBacktester`` directly:
    The backtester needs per-prediction lists by domain, which we
    don't centrally collect. PerModelTracker accumulates realized
    PnL per domain from settlement events — derivative weekly
    deltas give us the same correlation/diversification signal at
    near-zero cost. Idempotent within a week.

Wired via ``deploy/systemd/sibyl-multidomain-correlation.{service,
timer}`` (Sunday 00:30 UTC weekly, 30 min after walkforward_snapshot
so its file is fresh).
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_WALKFORWARD_DIR = Path("data/walkforward")
DEFAULT_OUTPUT_DIR = Path("data/multidomain")
# Trailing window: 12 weeks (~3 months). Long enough to be
# statistically meaningful, short enough to react to regime shifts.
DEFAULT_TRAILING_WEEKS = 12


def _iso_week(dt: datetime) -> str:
    yr, wk, _ = dt.isocalendar()
    return f"{yr}-W{wk:02d}"


def _load_per_domain_pnl_history(walkforward_dir: Path) -> dict[str, list[dict]]:
    """Return {domain: [{week, realized_pnl_cents, ...}, ...]}.

    Each domain's history is taken from data/walkforward/<domain>.json
    which is the per-domain weekly snapshot produced by
    walkforward_snapshot.py.
    """
    out: dict[str, list[dict]] = {}
    if not walkforward_dir.exists():
        return out
    for path in sorted(walkforward_dir.glob("*.json")):
        domain = path.stem
        try:
            history = json.loads(path.read_text())
            if isinstance(history, list):
                out[domain] = history
        except Exception:  # noqa: BLE001 — corrupt file shouldn't abort
            logger.warning("Could not parse %s", path, exc_info=True)
    return out


def _compute_weekly_pnl_deltas(
    history_by_domain: dict[str, list[dict]],
) -> dict[str, dict[str, float]]:
    """Convert cumulative PnL history to per-week PnL change.

    Returns ``{domain: {week: delta_cents}}``. Week-N delta = pnl[N] -
    pnl[N-1]. The first observation has no delta.
    """
    deltas: dict[str, dict[str, float]] = {}
    for domain, history in history_by_domain.items():
        if len(history) < 2:
            continue
        per_week: dict[str, float] = {}
        for prev, cur in zip(history, history[1:], strict=False):
            cur_pnl = float(cur.get("realized_pnl_cents", 0) or 0)
            prev_pnl = float(prev.get("realized_pnl_cents", 0) or 0)
            per_week[cur.get("week", "")] = cur_pnl - prev_pnl
        deltas[domain] = per_week
    return deltas


def _correlation(x: list[float], y: list[float]) -> float | None:
    """Pearson correlation, or None when degenerate."""
    if len(x) != len(y) or len(x) < 2:
        return None
    n = float(len(x))
    mx = sum(x) / n
    my = sum(y) / n
    cov = sum((xi - mx) * (yi - my) for xi, yi in zip(x, y, strict=True)) / n
    var_x = sum((xi - mx) ** 2 for xi in x) / n
    var_y = sum((yi - my) ** 2 for yi in y) / n
    if var_x <= 0 or var_y <= 0:
        return None
    return cov / math.sqrt(var_x * var_y)


def _stddev(x: list[float]) -> float:
    if len(x) < 2:
        return 0.0
    m = sum(x) / len(x)
    return math.sqrt(sum((xi - m) ** 2 for xi in x) / len(x))


def compute_snapshot(
    deltas_by_domain: dict[str, dict[str, float]],
    *,
    trailing_weeks: int = DEFAULT_TRAILING_WEEKS,
) -> dict:
    """Build the snapshot dict written to data/multidomain/."""
    # Find the union of recent weeks across all domains, take the last
    # `trailing_weeks` of them (deterministic ordering).
    all_weeks: set[str] = set()
    for per_week in deltas_by_domain.values():
        all_weeks.update(per_week.keys())
    sorted_weeks = sorted(all_weeks)[-trailing_weeks:]
    if not sorted_weeks:
        return {"error": "no overlapping weeks"}

    # Build aligned series per domain (missing weeks → 0)
    series: dict[str, list[float]] = {}
    for domain, per_week in deltas_by_domain.items():
        series[domain] = [per_week.get(w, 0.0) for w in sorted_weeks]

    # Pairwise correlations
    domains = sorted(series.keys())
    correlation_matrix: dict[str, dict[str, float | None]] = {}
    for d1 in domains:
        row: dict[str, float | None] = {}
        for d2 in domains:
            if d1 == d2:
                row[d2] = 1.0
            else:
                row[d2] = _correlation(series[d1], series[d2])
        correlation_matrix[d1] = row

    # Diversification ratio: sum(sigma_i) / sigma_portfolio (equal-weight)
    sigmas = [_stddev(series[d]) for d in domains]
    if domains:
        portfolio = [
            sum(series[d][i] for d in domains) / len(domains) for i in range(len(sorted_weeks))
        ]
    else:
        portfolio = []
    sigma_portfolio = _stddev(portfolio)
    weighted_sum_sigma = sum(s / max(len(domains), 1) for s in sigmas)
    diversification_ratio = weighted_sum_sigma / sigma_portfolio if sigma_portfolio > 0 else None

    return {
        "as_of": datetime.now(UTC).isoformat(),
        "trailing_weeks": len(sorted_weeks),
        "weeks": sorted_weeks,
        "domains": domains,
        "per_domain_sigma_cents": dict(zip(domains, sigmas, strict=True)),
        "correlation_matrix": correlation_matrix,
        "portfolio_sigma_cents": sigma_portfolio,
        "diversification_ratio": diversification_ratio,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--walkforward-dir", type=Path, default=DEFAULT_WALKFORWARD_DIR)
    p.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    p.add_argument("--trailing-weeks", type=int, default=DEFAULT_TRAILING_WEEKS)
    p.add_argument(
        "--week",
        type=str,
        default=None,
        help="ISO week label for the output filename (default: current)",
    )
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    history = _load_per_domain_pnl_history(args.walkforward_dir)
    if not history:
        logger.info("No walkforward history at %s — nothing to snapshot", args.walkforward_dir)
        return 0

    deltas = _compute_weekly_pnl_deltas(history)
    if not deltas:
        logger.info("Not enough history for deltas (need >=2 weeks per domain)")
        return 0

    snapshot = compute_snapshot(deltas, trailing_weeks=args.trailing_weeks)
    week = args.week or _iso_week(datetime.now(UTC))

    args.output_dir.mkdir(parents=True, exist_ok=True)
    out_path = args.output_dir / f"correlation_{week}.json"
    out_path.write_text(json.dumps(snapshot, indent=2))
    logger.info(
        "multidomain correlation snapshot for %s: domains=%s div_ratio=%s",
        week,
        snapshot.get("domains", []),
        snapshot.get("diversification_ratio"),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
