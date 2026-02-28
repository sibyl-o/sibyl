#!/usr/bin/env python3
"""Side-by-side comparison of paper trading models."""

import json
import sys
from datetime import UTC, datetime
from math import exp
from pathlib import Path

import numpy as np

MODELS = [
    ("v8", "data/paper_state_v8.json", "models/crypto_v8"),
    ("v9", "data/paper_state_v9.json", "models/crypto_v9"),
    ("v10", "data/paper_state_v10.json", "models/crypto_v10"),
    ("v11", "data/paper_state_v11.json", "models/crypto_v11"),
    ("v13", "data/paper_state_v13.json", "models/crypto_v13"),
]


def load_checkpoint(path: str) -> dict | None:
    p = Path(path)
    if not p.exists():
        return None
    with open(p) as f:
        return json.load(f)


def load_metrics(model_dir: str) -> dict | None:
    p = Path(model_dir) / "metrics.json"
    if not p.exists():
        return None
    with open(p) as f:
        return json.load(f)


def fmt_pnl(cents: float) -> str:
    v = cents / 100
    sign = "+" if v >= 0 else ""
    return f"{sign}{v:.2f}"


def fmt_pct(v: float) -> str:
    sign = "+" if v >= 0 else ""
    return f"{sign}{v:.2f}%"


def _equity(c: dict) -> str:
    total = c["initial_equity_cents"] + c["realized_pnl_cents"] + c["unrealized_pnl_cents"]
    return f"${total / 100:,.2f}"


def _return(c: dict) -> str:
    pnl = c["realized_pnl_cents"] + c["unrealized_pnl_cents"]
    return fmt_pct(pnl / c["initial_equity_cents"] * 100)


def _win_rate(c: dict) -> str:
    if c["trade_count"] > 0:
        return f"{c['winning_trades'] / c['trade_count']:.1%}"
    return "N/A"


def _calmar(c: dict) -> str:
    """Calmar ratio = annualized return / max drawdown."""
    pnl = c["realized_pnl_cents"] + c["unrealized_pnl_cents"]
    ret = pnl / c["initial_equity_cents"]
    max_dd = c.get("drawdown", {}).get("max_drawdown_pct", 0)
    if max_dd == 0:
        return "N/A"
    start = c.get("start_time")
    if start:
        days = max((datetime.now(UTC) - datetime.fromisoformat(start)).total_seconds() / 86400, 1)
    else:
        days = 1
    ann_ret = ret * (365.25 / days)
    calmar = ann_ret / max_dd
    return f"{calmar:.2f}"


def _capital_util(c: dict) -> str:
    """Capital utilization = sum(position notional) / equity."""
    positions = c.get("positions", {})
    if not positions:
        return "0%"
    total_notional = 0
    for p in positions.values():
        qty = p.get("quantity", 0)
        fills = p.get("fills_fifo", [])
        if fills:
            total_cost = sum(f[0] * f[1] for f in fills)
            total_qty = sum(f[1] for f in fills)
            avg_price = total_cost / max(total_qty, 1)
        else:
            avg_price = 50
        total_notional += abs(qty * avg_price)
    equity = c["initial_equity_cents"] + c["realized_pnl_cents"] + c["unrealized_pnl_cents"]
    if equity <= 0:
        return "N/A"
    return f"{total_notional / equity:.0%}"


def _sharpe(c: dict) -> str:
    """Annualized Sharpe ratio from PnL history."""
    history = c.get("pnl_history", [])
    if len(history) < 10:
        return "N/A"
    equities = [h["equity_cents"] for h in history]
    returns = [
        (equities[i] - equities[i - 1]) / equities[i - 1]
        for i in range(1, len(equities))
        if equities[i - 1] > 0
    ]
    if not returns or np.std(returns) == 0:
        return "N/A"
    intervals_sec = [
        (datetime.fromisoformat(history[i]["ts"]) - datetime.fromisoformat(history[i - 1]["ts"])).total_seconds()
        for i in range(1, len(history))
    ]
    avg_interval = np.mean(intervals_sec)
    if avg_interval <= 0:
        return "N/A"
    periods_per_year = 365.25 * 86400 / avg_interval
    sharpe = float(np.mean(returns) / np.std(returns) * np.sqrt(periods_per_year))
    return f"{sharpe:.2f}"


def _sortino(c: dict) -> str:
    """Annualized Sortino ratio from PnL history."""
    history = c.get("pnl_history", [])
    if len(history) < 10:
        return "N/A"
    equities = [h["equity_cents"] for h in history]
    returns = [
        (equities[i] - equities[i - 1]) / equities[i - 1]
        for i in range(1, len(equities))
        if equities[i - 1] > 0
    ]
    if not returns:
        return "N/A"
    downside = [r for r in returns if r < 0]
    if not downside:
        return "+inf"
    downside_std = float(np.std(downside))
    if downside_std == 0:
        return "N/A"
    intervals_sec = [
        (datetime.fromisoformat(history[i]["ts"]) - datetime.fromisoformat(history[i - 1]["ts"])).total_seconds()
        for i in range(1, len(history))
    ]
    avg_interval = np.mean(intervals_sec)
    if avg_interval <= 0:
        return "N/A"
    periods_per_year = 365.25 * 86400 / avg_interval
    sortino = float(np.mean(returns) / downside_std * np.sqrt(periods_per_year))
    return f"{sortino:.2f}"


def main() -> None:
    try:
        from rich.console import Console
        from rich.table import Table
    except ImportError:
        print("pip install rich", file=sys.stderr)
        sys.exit(1)

    console = Console()
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")

    # Header
    table = Table(
        title=f"Paper Trading Comparison — {now}",
        show_header=True,
        header_style="bold cyan",
        title_style="bold",
    )
    table.add_column("Metric", style="bold", min_width=14)

    data: list[tuple[str, dict | None, dict | None]] = []
    for name, ckpt_path, model_dir in MODELS:
        ckpt = load_checkpoint(ckpt_path)
        metrics = load_metrics(model_dir)
        data.append((name, ckpt, metrics))
        table.add_column(name, justify="right", min_width=10)

    # Model info rows
    rows: list[tuple[str, list[str]]] = []

    # Training metrics
    rows.append(("── Model ──", [""] * len(data)))
    metric_keys = [
        ("Accuracy", "accuracy"), ("AUC", "auc"),
        ("Features", "n_features"), ("PBO", "pbo"),
    ]
    for label, key in metric_keys:
        vals = []
        for _, _, m in data:
            if m and key in m:
                v = m[key]
                vals.append(f"{v:.0%}" if isinstance(v, float) and v < 1 else str(v))
            else:
                vals.append("—")
        rows.append((label, vals))

    # Live performance
    rows.append(("── Live ──", [""] * len(data)))
    live_metrics = [
        ("Equity", _equity),
        ("Return", _return),
        ("Realized P&L", lambda c: fmt_pnl(c["realized_pnl_cents"])),
        ("Unreal. P&L", lambda c: fmt_pnl(c["unrealized_pnl_cents"])),
        ("Trades", lambda c: str(c["trade_count"])),
        ("Win Rate", _win_rate),
        ("Positions", lambda c: str(len(c["positions"]))),
        ("Max DD", lambda c: f"{c.get('drawdown', {}).get('max_drawdown_pct', 0):.2%}"),
        ("Calmar", _calmar),
        ("Capital Out", _capital_util),
        ("Sharpe", _sharpe),
        ("Sortino", _sortino),
        ("KS", lambda c: "ACTIVE" if c.get("kill_switch", {}).get("active") else "OK"),
    ]
    for label, fn in live_metrics:
        vals = []
        for _, ckpt, _ in data:
            if ckpt:
                try:
                    vals.append(fn(ckpt))
                except Exception:
                    vals.append("—")
            else:
                vals.append("—")
        rows.append((label, vals))

    # Build table
    for label, vals in rows:
        if label.startswith("──"):
            table.add_section()
            table.add_row(f"[bold yellow]{label}[/]", *["" for _ in vals])
        else:
            # Highlight best equity/return
            styled = list(vals)
            table.add_row(label, *styled)

    console.print()
    console.print(table)
    console.print()


if __name__ == "__main__":
    main()
