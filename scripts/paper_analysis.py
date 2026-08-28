#!/usr/bin/env python3
"""Paper trading cross-version analysis.

Read-only analysis of trade logs, checkpoints, and model artifacts to produce
a comprehensive report comparing paper trading performance across model versions.

Outputs:
    - Rich console tables to stdout
    - Matplotlib plots to reports/paper_analysis_YYYYMMDD/

Usage:
    uv run python scripts/paper_analysis.py
    uv run python scripts/paper_analysis.py --versions 8 9 10
    uv run python scripts/paper_analysis.py --no-plots
"""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

console = Console()

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = PROJECT_ROOT / "logs"
MODEL_DIR = PROJECT_ROOT / "models"
DATA_DIR = PROJECT_ROOT / "data"

DEFAULT_VERSIONS = [8, 9, 10, 11, 12]


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def iter_events(version: int) -> list[dict]:
    """Load all JSONL events for a version (including rotated files)."""
    log_path = LOG_DIR / f"trading_v{version}"
    if not log_path.exists():
        return []

    events: list[dict] = []
    # Rotated files first (older), then current
    rotated = sorted(log_path.glob("trades.jsonl.*"), reverse=True)
    files = list(rotated) + [log_path / "trades.jsonl"]

    for fp in files:
        if not fp.exists():
            continue
        with open(fp) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return events


def parse_timestamp(ts: str) -> datetime:
    """Parse ISO timestamp, handling timezone-aware strings."""
    # Strip trailing Z or +00:00 for fromisoformat compatibility
    ts = ts.replace("Z", "+00:00")
    return datetime.fromisoformat(ts)


def percentile(values: list[float], p: float) -> float:
    """Simple percentile (0-100 scale)."""
    if not values:
        return float("nan")
    s = sorted(values)
    k = (len(s) - 1) * p / 100.0
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return s[int(k)]
    return s[f] * (c - k) + s[c] * (k - f)


def fmt_pct(v: float) -> str:
    """Format as percentage string."""
    return f"{v:.1%}"


def fmt_cents(v: float | int) -> str:
    """Format cents as dollar amount."""
    return f"${v / 100:.2f}"


# ---------------------------------------------------------------------------
# Module 1: Equity Curve Extraction
# ---------------------------------------------------------------------------


def extract_equity_curves(
    all_events: dict[int, list[dict]],
) -> dict[int, list[tuple[datetime, int]]]:
    """Extract timestamp → equity_cents time series per version."""
    curves: dict[int, list[tuple[datetime, int]]] = {}
    for version, events in all_events.items():
        points: list[tuple[datetime, int]] = []
        for ev in events:
            if ev.get("event") == "equity_snapshot":
                ts = parse_timestamp(ev["timestamp"])
                eq = ev["data"]["equity_cents"]
                points.append((ts, eq))
        curves[version] = sorted(points)
    return curves


def compute_equity_metrics(
    curves: dict[int, list[tuple[datetime, int]]],
) -> dict[int, dict[str, float]]:
    """Compute Sharpe, max drawdown, return vol for each version."""
    metrics: dict[int, dict[str, float]] = {}
    for version, points in curves.items():
        if len(points) < 2:
            metrics[version] = {
                "sharpe": float("nan"),
                "max_dd_pct": 0.0,
                "return_vol": 0.0,
                "final_equity": points[-1][1] if points else 1_000_000,
                "total_return_pct": 0.0,
                "time_hours": 0.0,
            }
            continue

        equities = [p[1] for p in points]
        start_eq = equities[0]
        final_eq = equities[-1]

        # Returns between snapshots
        returns = [
            (equities[i] - equities[i - 1]) / equities[i - 1]
            for i in range(1, len(equities))
            if equities[i - 1] > 0
        ]

        # Max drawdown
        peak = equities[0]
        max_dd = 0.0
        for eq in equities:
            peak = max(peak, eq)
            dd = (peak - eq) / peak if peak > 0 else 0
            max_dd = max(max_dd, dd)

        # Time span in hours
        dt_hours = (points[-1][0] - points[0][0]).total_seconds() / 3600

        # Annualized metrics (assume ~1min snapshots)
        mean_ret = sum(returns) / len(returns) if returns else 0
        var_ret = sum((r - mean_ret) ** 2 for r in returns) / len(returns) if returns else 0
        std_ret = math.sqrt(var_ret)

        # Annualize: snapshots per hour ≈ len(points) / dt_hours
        if dt_hours > 0 and std_ret > 0:
            snapshots_per_hour = len(points) / dt_hours
            ann_factor = math.sqrt(snapshots_per_hour * 8760)  # hours/year
            sharpe = (mean_ret / std_ret) * ann_factor
        else:
            sharpe = float("nan")

        metrics[version] = {
            "sharpe": sharpe,
            "max_dd_pct": max_dd,
            "return_vol": std_ret,
            "final_equity": final_eq,
            "total_return_pct": (final_eq - start_eq) / start_eq if start_eq else 0,
            "time_hours": dt_hours,
        }
    return metrics


def print_equity_table(
    metrics: dict[int, dict[str, float]],
) -> None:
    """Print equity performance table."""
    table = Table(title="Equity Performance")
    table.add_column("Version", style="cyan")
    table.add_column("Final Equity", justify="right")
    table.add_column("Return", justify="right")
    table.add_column("Max DD", justify="right", style="red")
    table.add_column("Sharpe", justify="right")
    table.add_column("Hours", justify="right")

    for v in sorted(metrics):
        m = metrics[v]
        table.add_row(
            f"v{v}",
            fmt_cents(m["final_equity"]),
            fmt_pct(m["total_return_pct"]),
            fmt_pct(m["max_dd_pct"]),
            f"{m['sharpe']:.2f}" if not math.isnan(m["sharpe"]) else "N/A",
            f"{m['time_hours']:.1f}",
        )
    console.print(table)


# ---------------------------------------------------------------------------
# Module 2: Signal Quality Analysis
# ---------------------------------------------------------------------------


def extract_signals(
    all_events: dict[int, list[dict]],
) -> dict[int, list[dict]]:
    """Extract signal events per version."""
    signals: dict[int, list[dict]] = {}
    for version, events in all_events.items():
        sigs = [ev["data"] for ev in events if ev.get("event") == "signal"]
        signals[version] = sigs
    return signals


def print_signal_table(signals: dict[int, list[dict]]) -> None:
    """Print signal quality distribution table."""
    table = Table(title="Signal Quality Distribution")
    table.add_column("Version", style="cyan")
    table.add_column("Count", justify="right")
    table.add_column("Approved", justify="right", style="green")
    table.add_column("Blocked", justify="right", style="red")
    table.add_column("Edge Mean", justify="right")
    table.add_column("Edge Med", justify="right")
    table.add_column("Edge P5", justify="right")
    table.add_column("Edge P95", justify="right")
    table.add_column("Prob Mean", justify="right")

    for v in sorted(signals):
        sigs = signals[v]
        if not sigs:
            table.add_row(f"v{v}", "0", "-", "-", "-", "-", "-", "-", "-")
            continue
        edges = [s.get("edge_cents", 0) for s in sigs]
        probs = [s.get("model_prob", 0) for s in sigs if s.get("model_prob") is not None]
        approved = sum(1 for s in sigs if s.get("risk_approved", False))
        blocked = len(sigs) - approved

        table.add_row(
            f"v{v}",
            str(len(sigs)),
            str(approved),
            str(blocked),
            f"{sum(edges) / len(edges):.1f}¢",
            f"{percentile(edges, 50):.1f}¢",
            f"{percentile(edges, 5):.1f}¢",
            f"{percentile(edges, 95):.1f}¢",
            f"{sum(probs) / len(probs):.3f}" if probs else "N/A",
        )
    console.print(table)


def print_signal_breakdown(signals: dict[int, list[dict]]) -> None:
    """Print signal breakdown by asset, direction, contract type."""
    table = Table(title="Signal Breakdown (Approved Only)")
    table.add_column("Version", style="cyan")
    table.add_column("BTC", justify="right")
    table.add_column("ETH", justify="right")
    table.add_column("YES", justify="right")
    table.add_column("NO", justify="right")
    table.add_column("Above(B)", justify="right")
    table.add_column("Below(T)", justify="right")

    for v in sorted(signals):
        approved = [s for s in signals[v] if s.get("risk_approved", False)]
        if not approved:
            table.add_row(f"v{v}", "0", "0", "0", "0", "0", "0")
            continue

        btc = sum(1 for s in approved if "BTC" in s.get("contract_id", ""))
        eth = sum(1 for s in approved if "ETH" in s.get("contract_id", ""))
        yes = sum(1 for s in approved if s.get("side") == "yes")
        no = sum(1 for s in approved if s.get("side") == "no")
        above = sum(1 for s in approved if "-B" in s.get("contract_id", ""))
        below = sum(1 for s in approved if "-T" in s.get("contract_id", ""))

        table.add_row(
            f"v{v}",
            str(btc),
            str(eth),
            str(yes),
            str(no),
            str(above),
            str(below),
        )
    console.print(table)


# ---------------------------------------------------------------------------
# Module 3: Fill Analysis
# ---------------------------------------------------------------------------


def extract_fills(all_events: dict[int, list[dict]]) -> dict[int, list[dict]]:
    """Extract fill events per version."""
    fills: dict[int, list[dict]] = {}
    for version, events in all_events.items():
        f = []
        for ev in events:
            if ev.get("event") == "fill":
                fill_data = dict(ev["data"])
                fill_data["_timestamp"] = ev["timestamp"]
                f.append(fill_data)
        fills[version] = f
    return fills


def print_fill_table(fills: dict[int, list[dict]]) -> None:
    """Print fill analysis table."""
    table = Table(title="Fill Analysis")
    table.add_column("Version", style="cyan")
    table.add_column("Fills", justify="right")
    table.add_column("Avg Price", justify="right")
    table.add_column("BTC", justify="right")
    table.add_column("ETH", justify="right")
    table.add_column("YES", justify="right")
    table.add_column("NO", justify="right")
    table.add_column("First Fill", justify="right")
    table.add_column("Last Fill", justify="right")

    for v in sorted(fills):
        f = fills[v]
        if not f:
            table.add_row(f"v{v}", "0", *["-"] * 7)
            continue

        prices = [x.get("price_cents", 0) for x in f]
        btc = sum(1 for x in f if "BTC" in x.get("contract_id", ""))
        eth = sum(1 for x in f if "ETH" in x.get("contract_id", ""))
        yes = sum(1 for x in f if x.get("side") == "yes")
        no = sum(1 for x in f if x.get("side") == "no")

        timestamps = [x["_timestamp"] for x in f]
        first_ts = min(timestamps)[:19]
        last_ts = max(timestamps)[:19]

        table.add_row(
            f"v{v}",
            str(len(f)),
            f"{sum(prices) / len(prices):.1f}¢",
            str(btc),
            str(eth),
            str(yes),
            str(no),
            first_ts,
            last_ts,
        )
    console.print(table)


# ---------------------------------------------------------------------------
# Module 4: Risk Breach Analysis
# ---------------------------------------------------------------------------


def extract_breaches(all_events: dict[int, list[dict]]) -> dict[int, list[dict]]:
    """Extract risk breach events per version."""
    breaches: dict[int, list[dict]] = {}
    for version, events in all_events.items():
        b = []
        for ev in events:
            if ev.get("event") == "risk_breach":
                breach = dict(ev["data"])
                breach["_timestamp"] = ev["timestamp"]
                b.append(breach)
        breaches[version] = b
    return breaches


def print_breach_table(breaches: dict[int, list[dict]]) -> None:
    """Print risk breach breakdown by layer."""
    # Collect all unique layers
    all_layers: set[str] = set()
    for b_list in breaches.values():
        for b in b_list:
            all_layers.add(b.get("layer", "unknown"))
    layers = sorted(all_layers)

    table = Table(title="Risk Breaches by Layer")
    table.add_column("Version", style="cyan")
    table.add_column("Total", justify="right")
    for layer in layers:
        table.add_column(layer, justify="right")

    for v in sorted(breaches):
        b_list = breaches[v]
        counts = Counter(b.get("layer", "unknown") for b in b_list)
        row = [f"v{v}", str(len(b_list))]
        for layer in layers:
            c = counts.get(layer, 0)
            row.append(str(c) if c else "-")
        table.add_row(*row)
    console.print(table)


def print_vpin_timeline(breaches: dict[int, list[dict]], fills: dict[int, list[dict]]) -> None:
    """Show when VPIN first started blocking vs when fills occurred."""
    table = Table(title="VPIN Block Timeline")
    table.add_column("Version", style="cyan")
    table.add_column("First VPIN Block", justify="right")
    table.add_column("Last Fill", justify="right")
    table.add_column("Minutes Until Block", justify="right", style="red")

    for v in sorted(breaches):
        vpin_blocks = [b for b in breaches[v] if b.get("layer") == "vpin"]
        v_fills = fills.get(v, [])

        if not vpin_blocks:
            table.add_row(f"v{v}", "N/A", "-", "-")
            continue

        first_block_ts = parse_timestamp(min(b["_timestamp"] for b in vpin_blocks))

        if v_fills:
            last_fill_ts = parse_timestamp(max(f["_timestamp"] for f in v_fills))
            # Time from last fill to first VPIN block
            delta_mins = (first_block_ts - last_fill_ts).total_seconds() / 60
            table.add_row(
                f"v{v}",
                str(first_block_ts)[:19],
                str(last_fill_ts)[:19],
                f"{delta_mins:.1f}",
            )
        else:
            table.add_row(f"v{v}", str(first_block_ts)[:19], "N/A", "-")
    console.print(table)


# ---------------------------------------------------------------------------
# Module 5: Position Snapshot
# ---------------------------------------------------------------------------


def load_checkpoint(version: int) -> dict | None:
    """Load paper state checkpoint."""
    path = DATA_DIR / f"paper_state_v{version}.json"
    if not path.exists():
        return None
    with open(path) as f:
        return json.load(f)


def print_position_table(versions: list[int]) -> None:
    """Print current position snapshots from checkpoints."""
    table = Table(title="Current Positions (from checkpoints)")
    table.add_column("Version", style="cyan")
    table.add_column("Positions", justify="right")
    table.add_column("Cash", justify="right")
    table.add_column("Unrealized", justify="right")
    table.add_column("Realized", justify="right")
    table.add_column("Equity", justify="right")
    table.add_column("Trades", justify="right")
    table.add_column("Herfindahl", justify="right")

    for v in versions:
        cp = load_checkpoint(v)
        if cp is None:
            table.add_row(f"v{v}", *["-"] * 7)
            continue

        positions = cp.get("positions", {})
        cash = cp.get("cash_cents", 0)
        realized = cp.get("realized_pnl_cents", 0)
        unrealized = cp.get("unrealized_pnl_cents", 0)
        equity = cp.get("total_equity_cents", cash + unrealized)
        trades = cp.get("trade_count", 0)

        # Herfindahl concentration index
        if positions:
            total_exposure = sum(
                abs(p.get("quantity", 0) * p.get("avg_price_cents", 50)) for p in positions.values()
            )
            if total_exposure > 0:
                shares = [
                    abs(p.get("quantity", 0) * p.get("avg_price_cents", 50)) / total_exposure
                    for p in positions.values()
                ]
                hhi = sum(s**2 for s in shares)
            else:
                hhi = 0.0
        else:
            hhi = 0.0

        table.add_row(
            f"v{v}",
            str(len(positions)),
            fmt_cents(cash),
            fmt_cents(unrealized),
            fmt_cents(realized),
            fmt_cents(equity),
            str(trades),
            f"{hhi:.3f}",
        )
    console.print(table)


# ---------------------------------------------------------------------------
# Module 6: Cross-Version Model Comparison
# ---------------------------------------------------------------------------


def load_model_artifacts(version: int) -> dict[str, Any]:
    """Load metrics, features, and feature importance for a model version."""
    base = MODEL_DIR / f"crypto_v{version}"
    result: dict[str, Any] = {"version": version}

    metrics_path = base / "metrics.json"
    if metrics_path.exists():
        with open(metrics_path) as f:
            result["metrics"] = json.load(f)

    features_path = base / "features.json"
    if features_path.exists():
        with open(features_path) as f:
            result["features"] = json.load(f)

    importance_path = base / "feature_importance.json"
    if importance_path.exists():
        with open(importance_path) as f:
            result["importance"] = json.load(f)

    return result


def print_model_comparison(versions: list[int]) -> None:
    """Print cross-version model metrics comparison."""
    table = Table(title="Model Metrics Comparison")
    table.add_column("Metric", style="cyan")
    for v in versions:
        table.add_column(f"v{v}", justify="right")

    artifacts = {v: load_model_artifacts(v) for v in versions}

    rows = [
        ("Accuracy", "accuracy", lambda x: f"{x:.3f}"),
        ("AUC", "auc", lambda x: f"{x:.3f}"),
        ("Brier", "brier", lambda x: f"{x:.4f}"),
        ("Log Loss", "log_loss", lambda x: f"{x:.4f}"),
        ("PBO", "pbo", lambda x: f"{x:.3f}"),
        ("Features", "n_features", lambda x: str(int(x))),
        ("Original", "n_features_original", lambda x: str(int(x))),
        ("Val Year", "val_year", lambda x: str(int(x))),
        ("N Train", "n_train", lambda x: f"{int(x):,}"),
        ("N Val", "n_val", lambda x: f"{int(x):,}"),
        ("VA Width Med", "va_width_median", lambda x: f"{x:.4f}"),
    ]

    for label, key, formatter in rows:
        cells = [label]
        for v in versions:
            m = artifacts[v].get("metrics", {})
            val = m.get(key)
            if val is not None:
                cell = formatter(val)
                # Highlight v11's inflated metrics (2026 val year)
                if v == 11 and key in ("accuracy", "auc", "brier", "log_loss"):
                    cell += " *"
                cells.append(cell)
            else:
                cells.append("-")
        table.add_row(*cells)
    console.print()
    console.print(
        "[dim]* v11 uses val_year=2026 (same regime as training) — metrics likely inflated[/dim]"
    )
    console.print(table)


def print_feature_overlap(versions: list[int]) -> None:
    """Print Jaccard similarity matrix of selected feature sets."""
    artifacts = {v: load_model_artifacts(v) for v in versions}
    feature_sets = {
        v: set(a.get("features", [])) for v, a in artifacts.items() if a.get("features")
    }

    if len(feature_sets) < 2:
        return

    table = Table(title="Feature Overlap (Jaccard Similarity)")
    table.add_column("", style="cyan")
    for v in versions:
        if v in feature_sets:
            table.add_column(f"v{v}", justify="right")

    for v1 in versions:
        if v1 not in feature_sets:
            continue
        row = [f"v{v1}"]
        for v2 in versions:
            if v2 not in feature_sets:
                continue
            s1, s2 = feature_sets[v1], feature_sets[v2]
            if s1 or s2:
                jaccard = len(s1 & s2) / len(s1 | s2)
                row.append(f"{jaccard:.2f}")
            else:
                row.append("-")
        table.add_row(*row)
    console.print(table)


def print_top_features(versions: list[int], top_n: int = 10) -> None:
    """Print top features by importance for each version."""
    for v in versions:
        art = load_model_artifacts(v)
        imp = art.get("importance", {})
        if not imp:
            continue

        sorted_feats = sorted(imp.items(), key=lambda x: x[1], reverse=True)[:top_n]

        table = Table(title=f"Top {top_n} Features — v{v}")
        table.add_column("Feature", style="cyan")
        table.add_column("Importance", justify="right")
        table.add_column("Bar", justify="left")

        max_imp = sorted_feats[0][1] if sorted_feats else 1
        for feat, importance in sorted_feats:
            bar_len = int(30 * importance / max_imp)
            bar = "█" * bar_len
            table.add_row(feat, f"{importance:.4f}", bar)
        console.print(table)


# ---------------------------------------------------------------------------
# Plotting (optional — saved to reports/)
# ---------------------------------------------------------------------------


def make_plots(
    versions: list[int],
    curves: dict[int, list[tuple[datetime, int]]],
    signals: dict[int, list[dict]],
    fills: dict[int, list[dict]],
    breaches: dict[int, list[dict]],
    output_dir: Path,
) -> None:
    """Generate all matplotlib plots and save to output_dir."""
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.dates as mdates
        import matplotlib.pyplot as plt
    except ImportError:
        console.print("[yellow]matplotlib not installed — skipping plots[/yellow]")
        return

    output_dir.mkdir(parents=True, exist_ok=True)
    colors = {8: "#d65d0e", 9: "#458588", 10: "#98971a", 11: "#b16286", 12: "#689d6a"}

    # 1. Equity curves
    fig, ax = plt.subplots(figsize=(12, 6))
    for v in versions:
        pts = curves.get(v, [])
        if len(pts) < 2:
            continue
        times = [p[0] for p in pts]
        equity_dollars = [p[1] / 100 for p in pts]
        ax.plot(times, equity_dollars, label=f"v{v}", color=colors.get(v, "#666666"), linewidth=1.2)
    ax.set_title("Paper Trading Equity Curves")
    ax.set_ylabel("Equity ($)")
    ax.set_xlabel("Time")
    ax.legend()
    ax.grid(True, alpha=0.3)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d %H:%M"))
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(output_dir / "equity_curves.png", dpi=150)
    plt.close(fig)
    console.print("  Saved equity_curves.png")

    # 2. Edge distributions
    fig, ax = plt.subplots(figsize=(12, 6))
    for v in versions:
        sigs = signals.get(v, [])
        edges = [s.get("edge_cents", 0) for s in sigs if s.get("risk_approved", False)]
        if not edges:
            continue
        ax.hist(
            edges,
            bins=50,
            alpha=0.5,
            label=f"v{v} (n={len(edges)})",
            color=colors.get(v, "#666666"),
        )
    ax.set_title("Edge Distribution (Approved Signals)")
    ax.set_xlabel("Edge (cents)")
    ax.set_ylabel("Count")
    ax.legend()
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(output_dir / "edge_distributions.png", dpi=150)
    plt.close(fig)
    console.print("  Saved edge_distributions.png")

    # 3. VPIN timeline — fills over time with block cutoff
    fig, axes = plt.subplots(len(versions), 1, figsize=(12, 3 * len(versions)), squeeze=False)
    for idx, v in enumerate(versions):
        ax = axes[idx][0]
        v_fills = fills.get(v, [])
        v_breaches = [b for b in breaches.get(v, []) if b.get("layer") == "vpin"]

        if v_fills:
            fill_times = [parse_timestamp(f["_timestamp"]) for f in v_fills]
            ax.scatter(
                fill_times,
                [1] * len(fill_times),
                marker="|",
                s=100,
                color=colors.get(v, "#666"),
                label="fills",
            )

        if v_breaches:
            # Sample breach times (too many to plot all)
            breach_times = sorted(
                set(
                    parse_timestamp(b["_timestamp"]).replace(second=0, microsecond=0)
                    for b in v_breaches
                )
            )
            if len(breach_times) > 500:
                step = len(breach_times) // 500
                breach_times = breach_times[::step]
            ax.scatter(
                breach_times,
                [0] * len(breach_times),
                marker="|",
                s=50,
                color="red",
                alpha=0.3,
                label="VPIN blocks",
            )

        ax.set_title(f"v{v}: Fills vs VPIN Blocks")
        ax.set_yticks([0, 1])
        ax.set_yticklabels(["Blocked", "Filled"])
        ax.legend(loc="upper right")
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d %H:%M"))

    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(output_dir / "vpin_timeline.png", dpi=150)
    plt.close(fig)
    console.print("  Saved vpin_timeline.png")

    # 4. Feature importance (top 10 per version, side by side)
    n_versions = len(versions)
    fig, axes = plt.subplots(1, n_versions, figsize=(5 * n_versions, 8), squeeze=False)
    for idx, v in enumerate(versions):
        ax = axes[0][idx]
        art = load_model_artifacts(v)
        imp = art.get("importance", {})
        if not imp:
            ax.set_title(f"v{v}: No data")
            continue
        sorted_feats = sorted(imp.items(), key=lambda x: x[1], reverse=True)[:10]
        names = [f[0] for f in sorted_feats][::-1]
        values = [f[1] for f in sorted_feats][::-1]
        ax.barh(names, values, color=colors.get(v, "#666666"))
        ax.set_title(f"v{v} Top Features")
        ax.set_xlabel("Importance")
    fig.tight_layout()
    fig.savefig(output_dir / "feature_importance.png", dpi=150)
    plt.close(fig)
    console.print("  Saved feature_importance.png")

    # 5. Feature overlap heatmap
    artifacts = {v: load_model_artifacts(v) for v in versions}
    feature_sets = {
        v: set(a.get("features", [])) for v, a in artifacts.items() if a.get("features")
    }
    fv = [v for v in versions if v in feature_sets]
    if len(fv) >= 2:
        n = len(fv)
        matrix = [[0.0] * n for _ in range(n)]
        for i, v1 in enumerate(fv):
            for j, v2 in enumerate(fv):
                s1, s2 = feature_sets[v1], feature_sets[v2]
                matrix[i][j] = len(s1 & s2) / len(s1 | s2) if (s1 | s2) else 0

        fig, ax = plt.subplots(figsize=(8, 6))
        im = ax.imshow(matrix, cmap="YlOrBr", vmin=0, vmax=1)
        ax.set_xticks(range(n))
        ax.set_yticks(range(n))
        ax.set_xticklabels([f"v{v}" for v in fv])
        ax.set_yticklabels([f"v{v}" for v in fv])
        for i in range(n):
            for j in range(n):
                ax.text(j, i, f"{matrix[i][j]:.2f}", ha="center", va="center")
        fig.colorbar(im, label="Jaccard Similarity")
        ax.set_title("Feature Set Overlap")
        fig.tight_layout()
        fig.savefig(output_dir / "feature_overlap_heatmap.png", dpi=150)
        plt.close(fig)
        console.print("  Saved feature_overlap_heatmap.png")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description="Paper trading analysis")
    parser.add_argument(
        "--versions",
        nargs="+",
        type=int,
        default=DEFAULT_VERSIONS,
        help="Model versions to analyze (default: 8 9 10 11 12)",
    )
    parser.add_argument(
        "--no-plots",
        action="store_true",
        help="Skip matplotlib plot generation",
    )
    args = parser.parse_args()
    versions: list[int] = args.versions

    console.print(f"\n[bold]Paper Trading Analysis[/bold] — versions: {versions}\n")

    # Load all events
    console.print("[dim]Loading trade logs...[/dim]")
    all_events = {v: iter_events(v) for v in versions}
    for v in versions:
        console.print(f"  v{v}: {len(all_events[v]):,} events")

    # Module 1: Equity
    console.print("\n[bold]1. Equity Performance[/bold]")
    curves = extract_equity_curves(all_events)
    metrics = compute_equity_metrics(curves)
    print_equity_table(metrics)

    # Module 2: Signals
    console.print("\n[bold]2. Signal Quality[/bold]")
    signals = extract_signals(all_events)
    print_signal_table(signals)
    print_signal_breakdown(signals)

    # Module 3: Fills
    console.print("\n[bold]3. Fill Analysis[/bold]")
    fills = extract_fills(all_events)
    print_fill_table(fills)

    # Module 4: Risk Breaches
    console.print("\n[bold]4. Risk Breaches[/bold]")
    breaches = extract_breaches(all_events)
    print_breach_table(breaches)
    print_vpin_timeline(breaches, fills)

    # Module 5: Positions
    console.print("\n[bold]5. Current Positions[/bold]")
    print_position_table(versions)

    # Module 6: Model Comparison
    console.print("\n[bold]6. Model Comparison[/bold]")
    print_model_comparison(versions)
    print_feature_overlap(versions)
    print_top_features(versions)

    # Plots
    if not args.no_plots:
        today = datetime.now().strftime("%Y%m%d")
        output_dir = PROJECT_ROOT / "reports" / f"paper_analysis_{today}"
        console.print(f"\n[bold]Generating plots → {output_dir}[/bold]")
        make_plots(versions, curves, signals, fills, breaches, output_dir)

    console.print("\n[bold green]Analysis complete.[/bold green]\n")


if __name__ == "__main__":
    main()
