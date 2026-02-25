#!/usr/bin/env python3
"""Side-by-side comparison of paper trading models."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

MODELS = [
    ("v8", "data/paper_state_v8.json", "models/crypto_v8"),
    ("v9", "data/paper_state_v9.json", "models/crypto_v9"),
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


def main() -> None:
    try:
        from rich.console import Console
        from rich.table import Table
    except ImportError:
        print("pip install rich", file=sys.stderr)
        sys.exit(1)

    console = Console()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # Header
    table = Table(
        title=f"Paper Trading Comparison — {now}",
        show_header=True,
        header_style="bold cyan",
        title_style="bold",
    )
    table.add_column("Metric", style="bold", min_width=18)

    data: list[tuple[str, dict | None, dict | None]] = []
    for name, ckpt_path, model_dir in MODELS:
        ckpt = load_checkpoint(ckpt_path)
        metrics = load_metrics(model_dir)
        data.append((name, ckpt, metrics))
        table.add_column(name, justify="right", min_width=12)

    # Model info rows
    rows: list[tuple[str, list[str]]] = []

    # Training metrics
    rows.append(("── Model ──", [""]*len(data)))
    for label, key in [("Accuracy", "accuracy"), ("AUC", "auc"), ("Features", "n_features"), ("PBO", "pbo")]:
        vals = []
        for _, _, m in data:
            if m and key in m:
                v = m[key]
                vals.append(f"{v:.1%}" if isinstance(v, float) and v < 1 else str(v))
            else:
                vals.append("—")
        rows.append((label, vals))

    # Live performance
    rows.append(("── Live ──", [""]*len(data)))
    for label, fn in [
        ("Equity", lambda c: f"${(c['initial_equity_cents'] + c['realized_pnl_cents'] + c['unrealized_pnl_cents'])/100:,.2f}"),
        ("Return", lambda c: fmt_pct((c['realized_pnl_cents'] + c['unrealized_pnl_cents']) / c['initial_equity_cents'] * 100)),
        ("Realized P&L", lambda c: fmt_pnl(c['realized_pnl_cents'])),
        ("Unrealized P&L", lambda c: fmt_pnl(c['unrealized_pnl_cents'])),
        ("Trades", lambda c: str(c['trade_count'])),
        ("Win Rate", lambda c: f"{c['winning_trades']/c['trade_count']:.1%}" if c['trade_count'] > 0 else "N/A"),
        ("Open Positions", lambda c: str(len(c['positions']))),
        ("Max Drawdown", lambda c: f"{c.get('drawdown', {}).get('max_drawdown_pct', 0):.2%}"),
        ("Kill Switch", lambda c: "ACTIVE" if c.get('kill_switch', {}).get('active') else "OK"),
    ]:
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
