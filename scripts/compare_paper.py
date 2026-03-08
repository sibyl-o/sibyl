#!/usr/bin/env python3
"""Side-by-side comparison of paper trading models."""

import json
import sys
from datetime import UTC, datetime
from math import exp
from pathlib import Path

import numpy as np

MODELS = [
    ("v11", "data/paper_state_v11.json", "models/crypto_v11"),
    ("v14", "data/paper_state_v14.json", "models/crypto_v14"),
    ("v13", "data/paper_state_v13.json", "models/crypto_v13"),
    ("NHL", "data/paper_nhl_state.json", "models/nhl_v1"),
    ("Weath", "data/paper_state_weather_v2.json", "models/weather_v2"),
    ("Econ", "data/paper_economics_state.json", "models/economics_bayesian_v3"),
    ("VRP", "data/paper_vrp_state.json", None),
    ("DX-Edge", "ocaml/data/dx_edge_harvest_checkpoint.json", None),
]


def _normalize_ocaml_checkpoint(raw: dict) -> dict:
    """Convert OCaml sibyl-dx checkpoint to Python paper checkpoint format."""
    initial = raw.get("pnl_tracker_state", {}).get("initial_equity_cents", 1_000_000)
    total_equity = raw.get("total_equity_cents", initial)
    realized = total_equity - initial  # approximate (no unrealized breakdown)
    positions = {}
    for p in raw.get("positions", []):
        # OCaml instrument: ["Binary", {"contract_id": "..."}]
        inst = p.get("instrument", [])
        if isinstance(inst, list) and len(inst) >= 2 and isinstance(inst[1], dict):
            key = inst[1].get("contract_id", f"pos_{len(positions)}")
        else:
            key = f"pos_{len(positions)}"
        positions[key] = {
            "quantity": p.get("quantity", 0),
            "fills_fifo": [[p.get("avg_price_cents", 50), abs(p.get("quantity", 0))]],
        }
    pnl_state = raw.get("pnl_tracker_state", {})
    return {
        "initial_equity_cents": initial,
        "realized_pnl_cents": pnl_state.get("realized_pnl_cents", realized),
        "unrealized_pnl_cents": pnl_state.get("unrealized_pnl_cents", 0),
        "trade_count": raw.get("total_orders", 0),
        "winning_trades": pnl_state.get("winning_trades", 0),
        "positions": positions,
        "pnl_history": pnl_state.get("pnl_history", []),
        "drawdown": pnl_state.get("drawdown", {}),
        "kill_switch": raw.get("kill_switch_state", {}),
        "start_time": raw.get("saved_at"),
    }


def load_checkpoint(path: str) -> dict | None:
    p = Path(path)
    if not p.exists():
        return None
    with open(p) as f:
        raw = json.load(f)
    # Detect OCaml checkpoint by presence of total_equity_cents (no initial_equity_cents)
    if "total_equity_cents" in raw and "initial_equity_cents" not in raw:
        return _normalize_ocaml_checkpoint(raw)
    return raw


def load_metrics(model_dir: str | None) -> dict | None:
    if model_dir is None:
        return None
    # Try metrics.json first (crypto trainer), then metadata.json (sports/weather)
    p = Path(model_dir) / "metrics.json"
    if p.exists():
        with open(p) as f:
            return json.load(f)
    p = Path(model_dir) / "metadata.json"
    if p.exists():
        with open(p) as f:
            meta = json.load(f)
            # Sports/weather store metrics nested or at top level
            if "metrics" in meta:
                merged = dict(meta["metrics"])
                # Normalize key names
                if "win_accuracy" in merged:
                    merged.setdefault("accuracy", merged["win_accuracy"])
                if "win_auc" in merged:
                    merged.setdefault("auc", merged["win_auc"])
                merged.setdefault("n_features", meta.get("n_features", meta.get("n_features_final")))
                return merged
            # Weather stores at top level — normalize n_features
            meta.setdefault("n_features", meta.get("n_features_final"))
            return meta
    return None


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
