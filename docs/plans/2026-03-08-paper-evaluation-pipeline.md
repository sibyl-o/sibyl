# Crypto v11 Paper Trading Evaluation Pipeline

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Build an analysis script that reads existing paper trading logs and state to produce a full evaluation report (P&L curve, calibration, edge decay, cost analysis, hit rate), then add a settlement JSONL log for richer ongoing evaluation.

**Architecture:** Single analysis script reads `logs/trading_v11/trades.jsonl` (114K events: signals, fills, settlements) and `data/paper_state_v11.json` (equity curve, positions). Outputs Rich terminal report + JSON export. Separate small patch adds append-only `settlements.jsonl` for forward-looking calibration.

**Tech Stack:** Python, pandas (already installed), Rich (already installed), existing JSONL trade logs

---

## Data Available

| Source | Records | Key Fields |
|--------|---------|------------|
| `trades.jsonl` signals | 30,703 approved | model_prob, edge_cents, side, price_cents, strategy, trace_id |
| `trades.jsonl` fills | 467 | contract_id, side, price_cents, quantity, trace_id |
| `trades.jsonl` settlements | 2 | contract_id, outcome_yes, realized_pnl_cents, predicted_prob, entry_price |
| `paper_state_v11.json` pnl_history | 3,788 | ts, equity_cents (every ~30s since Feb 28) |
| `paper_state_v11.json` positions | 7 open | side, quantity, fills_fifo |

### Task 1: Analysis Script — Data Loading

**Files:**
- Create: `scripts/paper_eval.py`
- Test: Run manually with `uv run python scripts/paper_eval.py --state data/paper_state_v11.json --log logs/trading_v11/trades.jsonl`

**Step 1: Write the data loading module**

```python
#!/usr/bin/env python3
"""Paper trading evaluation report.

Reads trade logs (JSONL) and state checkpoint (JSON) to produce
a comprehensive evaluation of paper trading performance.

Usage:
    uv run python scripts/paper_eval.py --state data/paper_state_v11.json --log logs/trading_v11/trades.jsonl
    uv run python scripts/paper_eval.py --state data/paper_state_v11.json --log logs/trading_v11/trades.jsonl --export reports/paper_v11_eval/
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd


@dataclass
class TradeLogData:
    """Parsed trade log data."""
    signals: pd.DataFrame      # Approved signals with model_prob, edge, side
    fills: pd.DataFrame        # Order fills with price, quantity, trace_id
    settlements: pd.DataFrame  # Contract settlements with outcome, pnl
    equity: pd.DataFrame       # Equity snapshots from log
    risk_breaches: pd.DataFrame  # Rejected signals with breach reason


def load_trade_log(path: str) -> TradeLogData:
    """Load and parse trades.jsonl into categorized DataFrames."""
    signals, fills, settlements, equity, breaches = [], [], [], [], []

    with open(path) as f:
        for line in f:
            row = json.loads(line)
            ev = row.get("event")
            ts = row.get("timestamp")
            d = row.get("data", {})
            d["timestamp"] = ts

            if ev == "signal" and d.get("risk_approved"):
                signals.append(d)
            elif ev == "signal" and not d.get("risk_approved"):
                breaches.append(d)
            elif ev == "fill":
                fills.append(d)
            elif ev == "settlement":
                settlements.append(d)
            elif ev == "equity_snapshot":
                equity.append(d)

    def _to_df(rows: list[dict]) -> pd.DataFrame:
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows)
        if "timestamp" in df.columns:
            df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
        return df

    return TradeLogData(
        signals=_to_df(signals),
        fills=_to_df(fills),
        settlements=_to_df(settlements),
        equity=_to_df(equity),
        risk_breaches=_to_df(breaches),
    )


def load_state(path: str) -> dict:
    """Load paper trading state checkpoint."""
    with open(path) as f:
        return json.load(f)
```

**Step 2: Verify loading works**

Run: `uv run python -c "from scripts.paper_eval import load_trade_log; d = load_trade_log('logs/trading_v11/trades.jsonl'); print(f'signals={len(d.signals)}, fills={len(d.fills)}, settlements={len(d.settlements)}, equity={len(d.equity)}')"` — but since it's a script not a package, test inline at end of file with:

```python
if __name__ == "__main__":
    # Quick test if run directly
    ...
```

Actual verification: `uv run python scripts/paper_eval.py --state data/paper_state_v11.json --log logs/trading_v11/trades.jsonl`

Expected: Script runs, prints summary counts.

---

### Task 2: P&L Curve Analysis

**Files:**
- Modify: `scripts/paper_eval.py`

**Step 1: Add P&L curve section**

Reads the `pnl_history` from state (3,788 snapshots) and computes:
- Equity curve with daily returns
- Sharpe ratio (annualized, using daily returns)
- Max drawdown (peak-to-trough) with dates
- Calmar ratio (annual return / max drawdown)
- Win/loss days

```python
def analyze_pnl(state: dict) -> dict:
    """Compute P&L metrics from equity curve."""
    history = state.get("pnl_history", [])
    if not history:
        return {"error": "no pnl_history"}

    df = pd.DataFrame(history)
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    df = df.set_index("ts").sort_index()

    initial = state["initial_equity_cents"]
    current = df["equity_cents"].iloc[-1]
    duration_days = (df.index[-1] - df.index[0]).total_seconds() / 86400

    # Daily equity (resample to daily close)
    daily = df["equity_cents"].resample("1D").last().dropna()
    daily_returns = daily.pct_change().dropna()

    # Sharpe (annualized)
    if len(daily_returns) > 1 and daily_returns.std() > 0:
        sharpe = (daily_returns.mean() / daily_returns.std()) * (252 ** 0.5)
    else:
        sharpe = 0.0

    # Max drawdown
    running_max = df["equity_cents"].cummax()
    drawdown = (df["equity_cents"] - running_max) / running_max
    max_dd = drawdown.min()
    max_dd_date = drawdown.idxmin()

    # Peak and trough
    peak_val = running_max.loc[:max_dd_date].iloc[-1]
    trough_val = df["equity_cents"].loc[max_dd_date]

    # Win/loss days
    win_days = (daily_returns > 0).sum()
    loss_days = (daily_returns < 0).sum()
    flat_days = (daily_returns == 0).sum()

    # Calmar
    annual_return = (current / initial) ** (365 / max(duration_days, 1)) - 1
    calmar = annual_return / abs(max_dd) if max_dd != 0 else 0.0

    return {
        "initial_equity": initial,
        "current_equity": current,
        "net_return_pct": (current - initial) / initial * 100,
        "duration_days": round(duration_days, 1),
        "sharpe": round(sharpe, 2),
        "max_drawdown_pct": round(max_dd * 100, 2),
        "max_dd_date": str(max_dd_date)[:10],
        "peak_equity": peak_val,
        "trough_equity": trough_val,
        "calmar": round(calmar, 2),
        "annual_return_pct": round(annual_return * 100, 2),
        "win_days": int(win_days),
        "loss_days": int(loss_days),
        "flat_days": int(flat_days),
        "daily_returns": daily_returns,  # for display
        "equity_series": df["equity_cents"],  # for display
    }
```

**Step 2: Verify**

Run: `uv run python scripts/paper_eval.py --state data/paper_state_v11.json --log logs/trading_v11/trades.jsonl`

Expected: Prints P&L section with Sharpe, drawdown, return.

---

### Task 3: Trade Analysis (Hit Rate + Cost)

**Files:**
- Modify: `scripts/paper_eval.py`

**Step 1: Add trade analysis**

Join signals → fills by `trace_id` to pair model predictions with execution. For settled trades, compute win/loss. For open positions, compute unrealized.

```python
def analyze_trades(data: TradeLogData, state: dict) -> dict:
    """Analyze trade-level metrics: hit rate, costs, edge."""
    fills = data.fills
    signals = data.signals
    settlements = data.settlements

    if fills.empty:
        return {"error": "no fills"}

    # Join fills to signals via trace_id to get model_prob + edge
    if "trace_id" in fills.columns and "trace_id" in signals.columns:
        # Take first signal per trace_id (avoid duplicates)
        sig_cols = ["trace_id", "model_prob", "edge_cents", "strategy", "confidence"]
        sig_cols = [c for c in sig_cols if c in signals.columns]
        sig_dedup = signals[sig_cols].drop_duplicates(subset=["trace_id"], keep="first")
        merged = fills.merge(sig_dedup, on="trace_id", how="left")
    else:
        merged = fills.copy()

    n_fills = len(merged)
    total_qty = merged["quantity"].sum()
    total_notional = (merged["price_cents"] * merged["quantity"]).sum()
    avg_price = total_notional / total_qty if total_qty > 0 else 0

    # Edge stats
    edges = merged["edge_cents"].dropna()
    edge_stats = {
        "avg_edge": round(edges.mean(), 1) if len(edges) > 0 else 0,
        "median_edge": round(edges.median(), 1) if len(edges) > 0 else 0,
        "min_edge": int(edges.min()) if len(edges) > 0 else 0,
        "max_edge": int(edges.max()) if len(edges) > 0 else 0,
    }

    # Side balance
    yes_fills = len(merged[merged["side"] == "yes"])
    no_fills = len(merged[merged["side"] == "no"])

    # Settlement outcomes
    n_settled = len(settlements)
    if n_settled > 0:
        total_settlement_pnl = settlements["realized_pnl_cents"].sum()
        wins = (settlements["realized_pnl_cents"] > 0).sum()
        losses = (settlements["realized_pnl_cents"] <= 0).sum()
        avg_win = settlements.loc[settlements["realized_pnl_cents"] > 0, "realized_pnl_cents"].mean()
        avg_loss = settlements.loc[settlements["realized_pnl_cents"] <= 0, "realized_pnl_cents"].mean()
        profit_factor = abs(avg_win * wins / (avg_loss * losses)) if losses > 0 and avg_loss != 0 else float("inf")
    else:
        total_settlement_pnl = 0
        wins = losses = 0
        avg_win = avg_loss = 0
        profit_factor = 0

    # Realized P&L from state
    realized_pnl = state.get("realized_pnl_cents", 0)
    unrealized_pnl = state.get("unrealized_pnl_cents", 0)

    # Cost analysis: estimate from Kalshi fee model
    # Fee = 0.07 * p * (1-p) per side
    prices = merged["price_cents"].dropna()
    est_fees_per_contract = prices.apply(
        lambda p: 0.07 * (p/100) * (1 - p/100) * 100
    )
    total_est_fees = (est_fees_per_contract * merged["quantity"]).sum()
    est_slippage = 1.0 * total_qty  # 1¢ assumed slippage per contract

    return {
        "n_fills": n_fills,
        "total_contracts": int(total_qty),
        "avg_fill_price": round(avg_price, 1),
        "yes_fills": yes_fills,
        "no_fills": no_fills,
        "edge": edge_stats,
        "settlements": {
            "count": n_settled,
            "wins": int(wins),
            "losses": int(losses),
            "total_pnl_cents": int(total_settlement_pnl),
            "avg_win_cents": round(avg_win, 0) if avg_win else 0,
            "avg_loss_cents": round(avg_loss, 0) if avg_loss else 0,
            "profit_factor": round(profit_factor, 2),
        },
        "pnl": {
            "realized_cents": realized_pnl,
            "unrealized_cents": unrealized_pnl,
            "total_cents": realized_pnl + unrealized_pnl,
        },
        "costs": {
            "est_fees_cents": round(total_est_fees, 0),
            "est_slippage_cents": round(est_slippage, 0),
            "est_total_cost_cents": round(total_est_fees + est_slippage, 0),
            "cost_pct_of_notional": round((total_est_fees + est_slippage) / total_notional * 100, 2) if total_notional > 0 else 0,
        },
        "merged_fills": merged,  # for calibration analysis
    }
```

---

### Task 4: Calibration Analysis

**Files:**
- Modify: `scripts/paper_eval.py`

**Step 1: Add calibration from signals**

Even without settlement outcomes for most trades, we can analyze the model's probability distribution and compare fill-time prices to model predictions. For the 2 settled contracts, we have true calibration data.

```python
def analyze_calibration(data: TradeLogData, merged_fills: pd.DataFrame) -> dict:
    """Calibration analysis: model probability vs market-implied probability."""
    if merged_fills.empty or "model_prob" not in merged_fills.columns:
        return {"error": "no model_prob data"}

    probs = merged_fills["model_prob"].dropna()
    prices = merged_fills["price_cents"].dropna()

    # Model prob vs market-implied (fill price / 100)
    # For YES: market_implied = fill_price/100
    # For NO: market_implied = 1 - fill_price/100
    implied = []
    for _, row in merged_fills.iterrows():
        p = row.get("price_cents", 0)
        side = row.get("side", "")
        if side == "yes":
            implied.append(p / 100.0)
        elif side == "no":
            implied.append(1.0 - p / 100.0)
        else:
            implied.append(None)
    merged_fills = merged_fills.copy()
    merged_fills["market_implied"] = implied
    merged_fills["edge_vs_market"] = merged_fills["model_prob"] - merged_fills["market_implied"]

    # Bin by model probability decile
    bins = [0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]
    merged_fills["prob_bin"] = pd.cut(merged_fills["model_prob"], bins=bins)
    bin_stats = merged_fills.groupby("prob_bin", observed=True).agg(
        count=("model_prob", "size"),
        avg_model_prob=("model_prob", "mean"),
        avg_market_implied=("market_implied", "mean"),
        avg_edge=("edge_vs_market", "mean"),
    ).reset_index()

    # Settlement calibration (if we have outcomes)
    settlement_cal = []
    settlements = data.settlements
    if not settlements.empty and "predicted_prob" in settlements.columns:
        for _, s in settlements.iterrows():
            pred = s.get("predicted_prob")
            outcome = s.get("outcome_yes")
            pnl = s.get("realized_pnl_cents", 0)
            side = s.get("side", "")
            # For calibration: did the position win?
            if side == "yes":
                won = outcome  # YES position wins if outcome_yes
            else:
                won = not outcome  # NO position wins if NOT outcome_yes
            settlement_cal.append({
                "contract_id": s.get("contract_id"),
                "predicted_prob": pred,
                "won": won,
                "pnl_cents": pnl,
            })

    return {
        "n_fills_with_prob": int(probs.notna().sum()),
        "avg_model_prob": round(probs.mean(), 3),
        "avg_market_implied": round(merged_fills["market_implied"].mean(), 3),
        "avg_edge_vs_market": round(merged_fills["edge_vs_market"].mean(), 3),
        "bin_stats": bin_stats,
        "settlement_calibration": settlement_cal,
    }
```

---

### Task 5: Risk Analysis

**Files:**
- Modify: `scripts/paper_eval.py`

**Step 1: Add risk breach analysis**

```python
def analyze_risk(data: TradeLogData) -> dict:
    """Analyze risk gate activity."""
    breaches = data.risk_breaches
    if breaches.empty:
        return {"total_breaches": 0}

    # Count by risk layer
    if "risk_layer" in breaches.columns:
        layer_counts = breaches["risk_layer"].value_counts().to_dict()
    else:
        layer_counts = {}

    return {
        "total_breaches": len(breaches),
        "total_approved": len(data.signals),
        "approval_rate_pct": round(len(data.signals) / (len(data.signals) + len(breaches)) * 100, 1) if (len(data.signals) + len(breaches)) > 0 else 0,
        "by_layer": layer_counts,
    }
```

---

### Task 6: Rich Terminal Report

**Files:**
- Modify: `scripts/paper_eval.py`

**Step 1: Add Rich display**

```python
def display_report(pnl: dict, trades: dict, cal: dict, risk: dict) -> None:
    """Display evaluation report using Rich."""
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table

    console = Console()

    # ── Header ──
    console.print(Panel(
        f"[bold]Crypto v11 Paper Trading Evaluation[/bold]\n"
        f"Duration: {pnl['duration_days']} days  |  "
        f"Return: [{'green' if pnl['net_return_pct'] >= 0 else 'red'}]"
        f"{pnl['net_return_pct']:+.2f}%[/]  |  "
        f"Sharpe: {pnl['sharpe']}  |  "
        f"Max DD: {pnl['max_drawdown_pct']:.2f}%",
        border_style="blue",
    ))

    # ── P&L Table ──
    t = Table(title="P&L Summary", show_header=True, header_style="bold cyan")
    t.add_column("Metric", min_width=20)
    t.add_column("Value", justify="right")
    t.add_row("Initial Equity", f"${pnl['initial_equity']/100:,.2f}")
    t.add_row("Current Equity", f"${pnl['current_equity']/100:,.2f}")
    t.add_row("Net Return", f"{pnl['net_return_pct']:+.2f}%")
    t.add_row("Annualized Return", f"{pnl['annual_return_pct']:+.2f}%")
    t.add_row("Sharpe Ratio", f"{pnl['sharpe']}")
    t.add_row("Max Drawdown", f"{pnl['max_drawdown_pct']:.2f}%")
    t.add_row("Calmar Ratio", f"{pnl['calmar']}")
    t.add_row("Win Days / Loss Days", f"{pnl['win_days']} / {pnl['loss_days']}")
    console.print(t)

    # ── Trade Stats ──
    t2 = Table(title="Trade Statistics", show_header=True, header_style="bold cyan")
    t2.add_column("Metric", min_width=20)
    t2.add_column("Value", justify="right")
    t2.add_row("Total Fills", f"{trades['n_fills']}")
    t2.add_row("Total Contracts", f"{trades['total_contracts']:,}")
    t2.add_row("Avg Fill Price", f"{trades['avg_fill_price']:.1f}¢")
    t2.add_row("YES / NO Fills", f"{trades['yes_fills']} / {trades['no_fills']}")
    t2.add_row("Avg Edge at Entry", f"{trades['edge']['avg_edge']:.1f}¢")
    t2.add_row("Median Edge", f"{trades['edge']['median_edge']:.1f}¢")
    t2.add_row("Edge Range", f"{trades['edge']['min_edge']}¢ — {trades['edge']['max_edge']}¢")
    t2.add_row("Realized P&L", f"${trades['pnl']['realized_cents']/100:+,.2f}")
    t2.add_row("Unrealized P&L", f"${trades['pnl']['unrealized_cents']/100:+,.2f}")
    console.print(t2)

    # ── Settlement Outcomes ──
    s = trades["settlements"]
    if s["count"] > 0:
        t3 = Table(title=f"Settlements ({s['count']} contracts)", show_header=True, header_style="bold cyan")
        t3.add_column("Metric", min_width=20)
        t3.add_column("Value", justify="right")
        t3.add_row("Wins / Losses", f"{s['wins']} / {s['losses']}")
        t3.add_row("Total Settlement P&L", f"${s['total_pnl_cents']/100:+,.2f}")
        t3.add_row("Avg Win", f"${s['avg_win_cents']/100:+,.2f}")
        t3.add_row("Avg Loss", f"${s['avg_loss_cents']/100:+,.2f}")
        t3.add_row("Profit Factor", f"{s['profit_factor']}")
        console.print(t3)
    else:
        console.print("[dim]No settlements yet (contracts haven't expired)[/dim]")

    # ── Cost Analysis ──
    c = trades["costs"]
    t4 = Table(title="Cost Analysis (estimated)", show_header=True, header_style="bold cyan")
    t4.add_column("Metric", min_width=20)
    t4.add_column("Value", justify="right")
    t4.add_row("Est. Fees (Kalshi RT)", f"${c['est_fees_cents']/100:,.2f}")
    t4.add_row("Est. Slippage (1¢/contract)", f"${c['est_slippage_cents']/100:,.2f}")
    t4.add_row("Total Est. Costs", f"${c['est_total_cost_cents']/100:,.2f}")
    t4.add_row("Cost % of Notional", f"{c['cost_pct_of_notional']:.2f}%")
    console.print(t4)

    # ── Calibration ──
    if "bin_stats" in cal and not cal["bin_stats"].empty:
        t5 = Table(title="Calibration: Model Prob vs Market Implied", show_header=True, header_style="bold cyan")
        t5.add_column("Prob Bin", min_width=12)
        t5.add_column("Count", justify="right")
        t5.add_column("Avg Model", justify="right")
        t5.add_column("Avg Market", justify="right")
        t5.add_column("Edge", justify="right")
        for _, row in cal["bin_stats"].iterrows():
            edge_val = row["avg_edge"]
            edge_color = "green" if edge_val > 0 else "red"
            t5.add_row(
                str(row["prob_bin"]),
                str(int(row["count"])),
                f"{row['avg_model_prob']:.3f}",
                f"{row['avg_market_implied']:.3f}",
                f"[{edge_color}]{edge_val:+.3f}[/{edge_color}]",
            )
        console.print(t5)

    # ── Risk Breaches ──
    if risk.get("total_breaches", 0) > 0:
        t6 = Table(title="Risk Gate Activity", show_header=True, header_style="bold cyan")
        t6.add_column("Metric", min_width=20)
        t6.add_column("Value", justify="right")
        t6.add_row("Total Signals", f"{risk['total_breaches'] + risk['total_approved']:,}")
        t6.add_row("Approved", f"{risk['total_approved']:,}")
        t6.add_row("Blocked", f"{risk['total_breaches']:,}")
        t6.add_row("Approval Rate", f"{risk['approval_rate_pct']:.1f}%")
        if risk.get("by_layer"):
            for layer, count in sorted(risk["by_layer"].items(), key=lambda x: -x[1])[:5]:
                t6.add_row(f"  {layer}", f"{count:,}")
        console.print(t6)
```

---

### Task 7: JSON Export + CLI

**Files:**
- Modify: `scripts/paper_eval.py`

**Step 1: Add export and CLI wiring**

```python
def export_report(pnl: dict, trades: dict, cal: dict, risk: dict, export_dir: str) -> None:
    """Export report data as JSON files."""
    out = Path(export_dir)
    out.mkdir(parents=True, exist_ok=True)

    # Strip non-serializable objects
    pnl_export = {k: v for k, v in pnl.items() if k not in ("daily_returns", "equity_series")}
    trades_export = {k: v for k, v in trades.items() if k != "merged_fills"}
    cal_export = {k: v for k, v in cal.items() if k != "bin_stats"}
    if "bin_stats" in cal and not cal["bin_stats"].empty:
        cal_export["bin_stats"] = cal["bin_stats"].to_dict(orient="records")

    (out / "pnl.json").write_text(json.dumps(pnl_export, indent=2, default=str))
    (out / "trades.json").write_text(json.dumps(trades_export, indent=2, default=str))
    (out / "calibration.json").write_text(json.dumps(cal_export, indent=2, default=str))
    (out / "risk.json").write_text(json.dumps(risk, indent=2, default=str))

    print(f"\nExported to {out}/")


def main() -> None:
    parser = argparse.ArgumentParser(description="Paper trading evaluation report")
    parser.add_argument("--state", required=True, help="Path to paper state JSON")
    parser.add_argument("--log", required=True, help="Path to trades.jsonl")
    parser.add_argument("--export", default=None, help="Export directory for JSON reports")
    args = parser.parse_args()

    state = load_state(args.state)
    data = load_trade_log(args.log)

    print(f"Loaded: {len(data.signals)} signals, {len(data.fills)} fills, "
          f"{len(data.settlements)} settlements, {len(data.equity)} equity snapshots")

    pnl = analyze_pnl(state)
    trades = analyze_trades(data, state)
    cal = analyze_calibration(data, trades.get("merged_fills", pd.DataFrame()))
    risk = analyze_risk(data)

    display_report(pnl, trades, cal, risk)

    if args.export:
        export_report(pnl, trades, cal, risk, args.export)


if __name__ == "__main__":
    main()
```

**Step 2: Run full report**

Run: `uv run python scripts/paper_eval.py --state data/paper_state_v11.json --log logs/trading_v11/trades.jsonl --export reports/paper_v11_eval/`

Expected: Rich terminal report with all 5 sections + JSON export.

**Step 3: Commit**

```bash
git add scripts/paper_eval.py
git commit -m "Add paper trading evaluation script (P&L, calibration, edge, costs, risk)"
```

---

### Task 8: Settlement JSONL Logger

**Files:**
- Modify: `src/sibyl/execution/live_trader.py` (in `_settle_expired`, around line 988)
- Create: none (uses existing file I/O)

**Context:** The `_settle_expired` method already logs to `trade_logger.log_settlement()` which writes to `trades.jsonl`. However, we want a dedicated append-only `settlements.jsonl` that's simpler to parse and survives log rotation. This goes right after the existing `log_settlement` call.

**Step 1: Find the settlement block in live_trader.py**

Look for `self._trade_logger` and `log_settlement` in `_settle_expired`.

**Step 2: Add append-only settlement log**

After the existing `log_settlement` call, add:

```python
# Append-only settlement log for evaluation
_settlement_log_path = Path(self._config.get("monitoring", {}).get("log_dir", "logs/trading")) / "settlements.jsonl"
_settlement_log_path.parent.mkdir(parents=True, exist_ok=True)
with open(_settlement_log_path, "a") as sf:
    settlement_record = {
        "timestamp": datetime.now(UTC).isoformat(),
        "contract_id": contract_id,
        "outcome_yes": favorable,
        "realized_pnl_cents": pnl,
        "predicted_prob": sig_data.get("model_prob"),
        "side": sig_data.get("side", ""),
        "entry_price_cents": sig_data.get("price_cents", 0),
        "quantity": self._pnl_tracker._positions.get(contract_id, {}).get("quantity", 0) if hasattr(self._pnl_tracker, "_positions") else 0,
        "edge_cents": sig_data.get("edge_cents", 0),
        "strategy": sig_data.get("strategy", ""),
        "domain": sig_data.get("domain", ""),
        "confidence": sig_data.get("confidence", 0),
    }
    sf.write(json.dumps(settlement_record) + "\n")
```

**Important:** This must be inserted carefully — read the actual `_settle_expired` method first to find the exact insertion point. The settlement log path should use the same log_dir as the trade logger.

**Step 3: Verify by checking the log dir exists and the file gets created on next settlement**

The paper trader does NOT need to restart — `_settle_expired` is called every cycle. But the change requires modifying `live_trader.py`, which means we need to restart the tmux session for the change to take effect.

**Step 4: Commit**

```bash
git add src/sibyl/execution/live_trader.py
git commit -m "Add append-only settlements.jsonl for evaluation pipeline"
```

---

### Task 9: Restart Paper Trader with New Code

**Step 1: Restart v11 paper trader in tmux**

```bash
# In tmux sibyl:0 (v11-paper):
# Ctrl+C to stop current
# Then restart:
uv run sibyl run --paper --config configs/paper_crypto_v11.toml --domain crypto -y 2>&1 | tee logs/paper_v11_$(date +%Y%m%d).log
```

**Step 2: Verify it starts correctly and picks up from checkpoint**

Expected: "Loaded checkpoint: 232 trades, 7 positions" in startup log.

---

### Task 10: Run First Evaluation

**Step 1: Generate report**

```bash
uv run python scripts/paper_eval.py \
  --state data/paper_state_v11.json \
  --log logs/trading_v11/trades.jsonl \
  --export reports/paper_v11_eval/
```

**Step 2: Review results and iterate**

Check the output for:
- Is Sharpe > 0? (positive expectancy)
- Is max DD reasonable? (<10%)
- Are edges positive in most probability bins? (calibration)
- Is cost % of notional < 5%? (not being eaten alive by fees)
- What's the approval rate? (risk gates not too tight/loose)

---

## Verification

```bash
# Analysis script works
uv run python scripts/paper_eval.py --state data/paper_state_v11.json --log logs/trading_v11/trades.jsonl

# JSON export works
ls reports/paper_v11_eval/*.json

# Settlement logger integrated
grep "settlements.jsonl" src/sibyl/execution/live_trader.py

# Paper trader running
tmux capture-pane -t sibyl:0 -p | tail -3

# All tests still pass
uv run pytest tests/unit/ -q
```
