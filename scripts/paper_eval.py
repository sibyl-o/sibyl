#!/usr/bin/env python3
"""Paper trading evaluation script.

Reads paper trading logs (JSONL) and state checkpoint (JSON) to produce
a comprehensive evaluation report with P&L analysis, trade statistics,
calibration, cost estimation, and risk gate activity.

Usage:
    uv run python scripts/paper_eval.py \\
        --state data/paper_state_v11.json \\
        --log logs/trading_v11/trades.jsonl
    uv run python scripts/paper_eval.py \\
        --state data/paper_state_v11.json \\
        --log logs/trading_v11/trades.jsonl \\
        --export reports/paper_v11_eval/
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

console = Console()

# ---------------------------------------------------------------------------
# 1. Data Loading
# ---------------------------------------------------------------------------


@dataclass
class TradeLogData:
    """Categorized DataFrames from trades.jsonl."""

    signals: pd.DataFrame = field(default_factory=pd.DataFrame)
    fills: pd.DataFrame = field(default_factory=pd.DataFrame)
    settlements: pd.DataFrame = field(default_factory=pd.DataFrame)
    equity: pd.DataFrame = field(default_factory=pd.DataFrame)
    risk_breaches: pd.DataFrame = field(default_factory=pd.DataFrame)
    orders: pd.DataFrame = field(default_factory=pd.DataFrame)


def load_trade_log(path: str) -> TradeLogData:
    """Load and parse trades.jsonl into categorized DataFrames."""
    signals: list[dict] = []
    fills: list[dict] = []
    settlements: list[dict] = []
    equity: list[dict] = []
    risk_breaches: list[dict] = []
    orders: list[dict] = []

    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            ts = obj.get("timestamp")
            event = obj.get("event", "")
            data = obj.get("data", {})
            record = {"timestamp": ts, **data}

            if event == "signal":
                if record.get("risk_approved", True):
                    signals.append(record)
                else:
                    # Blocked signals come from signal events with risk_approved=False.
                    # Separate risk_breach events duplicate
                    # these — skip them to avoid double-counting.
                    risk_breaches.append(record)
            elif event == "fill":
                fills.append(record)
            elif event == "settlement":
                settlements.append(record)
            elif event == "equity_snapshot":
                equity.append(record)
            elif event == "order":
                orders.append(record)
            elif event == "risk_breach":
                # Skip — already captured via signal events with risk_approved=False
                pass

    def to_df(rows: list[dict]) -> pd.DataFrame:
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows)
        if "timestamp" in df.columns:
            df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
            df.sort_values("timestamp", inplace=True)
            df.reset_index(drop=True, inplace=True)
        return df

    return TradeLogData(
        signals=to_df(signals),
        fills=to_df(fills),
        settlements=to_df(settlements),
        equity=to_df(equity),
        risk_breaches=to_df(risk_breaches),
        orders=to_df(orders),
    )


def load_state(path: str) -> dict:
    """Load paper trading state checkpoint."""
    with open(path) as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# 2. P&L Curve Analysis
# ---------------------------------------------------------------------------


def analyze_pnl(state: dict) -> dict:
    """Compute P&L metrics from equity curve in state checkpoint."""
    pnl_history = state.get("pnl_history", [])
    initial_equity = state.get("initial_equity_cents", 1_000_000)
    current_equity = state.get("kill_switch", {}).get(
        "current_equity_cents",
        state.get("cash_cents", initial_equity),
    )

    if not pnl_history:
        return {
            "initial_equity_cents": initial_equity,
            "current_equity_cents": current_equity,
            "net_return_pct": 0.0,
            "error": "no pnl_history in state",
        }

    # Build equity series
    ts_list = [pd.Timestamp(h["ts"], tz="UTC") for h in pnl_history]
    eq_list = [h["equity_cents"] for h in pnl_history]
    equity_series = pd.Series(eq_list, index=ts_list, name="equity_cents")

    # Daily equity: take last snapshot per calendar day
    daily_equity = equity_series.groupby(equity_series.index.date).last()
    daily_returns = daily_equity.pct_change().dropna()

    # Metrics
    net_return_pct = (current_equity - initial_equity) / initial_equity * 100
    start_date = ts_list[0]
    end_date = ts_list[-1]
    duration_days = (end_date - start_date).total_seconds() / 86400

    # Sharpe ratio (annualized, 252 trading days)
    if len(daily_returns) > 1 and daily_returns.std() > 0:
        sharpe = (daily_returns.mean() / daily_returns.std()) * math.sqrt(252)
    else:
        sharpe = 0.0

    # Max drawdown
    eq_array = np.array(eq_list, dtype=np.float64)
    running_max = np.maximum.accumulate(eq_array)
    drawdowns = (running_max - eq_array) / running_max
    max_dd_pct = float(drawdowns.max()) * 100
    max_dd_idx = int(drawdowns.argmax())
    peak_idx = int(eq_array[: max_dd_idx + 1].argmax())

    peak_date = ts_list[peak_idx]
    trough_date = ts_list[max_dd_idx]

    # CAGR annualized return
    annual_return_pct = (
        (current_equity / initial_equity) ** (365.25 / max(duration_days, 1)) - 1
    ) * 100
    calmar = annual_return_pct / max_dd_pct if max_dd_pct > 0 else float("inf")

    # Win/loss/flat days
    win_days = int((daily_returns > 0).sum())
    loss_days = int((daily_returns < 0).sum())
    flat_days = int((daily_returns == 0).sum())

    return {
        "initial_equity_cents": initial_equity,
        "current_equity_cents": current_equity,
        "net_return_pct": net_return_pct,
        "annual_return_pct": annual_return_pct,
        "sharpe": sharpe,
        "max_dd_pct": max_dd_pct,
        "peak_date": str(peak_date),
        "trough_date": str(trough_date),
        "calmar": calmar,
        "duration_days": duration_days,
        "start_date": str(start_date),
        "end_date": str(end_date),
        "win_days": win_days,
        "loss_days": loss_days,
        "flat_days": flat_days,
        "n_snapshots": len(pnl_history),
        "equity_series": equity_series,
        "daily_returns": daily_returns,
    }


# ---------------------------------------------------------------------------
# 3. Trade Analysis (Hit Rate + Cost)
# ---------------------------------------------------------------------------


def analyze_trades(data: TradeLogData, state: dict) -> dict:
    """Analyze trade-level metrics: hit rate, costs, edge."""
    fills = data.fills
    signals = data.signals
    settlements = data.settlements

    result: dict[str, Any] = {}

    if fills.empty:
        result["n_fills"] = 0
        result["merged_fills"] = pd.DataFrame()
        return result

    # Basic fill stats
    result["n_fills"] = len(fills)
    result["total_contracts"] = int(fills["quantity"].sum())
    result["avg_fill_price"] = float(fills["price_cents"].mean())

    # YES/NO balance
    yes_fills = fills[fills["side"] == "yes"]
    no_fills = fills[fills["side"] == "no"]
    result["yes_fills"] = len(yes_fills)
    result["no_fills"] = len(no_fills)
    result["yes_contracts"] = int(yes_fills["quantity"].sum()) if len(yes_fills) else 0
    result["no_contracts"] = int(no_fills["quantity"].sum()) if len(no_fills) else 0

    # Join fills to signals via trace_id to get model_prob + edge
    merged = pd.DataFrame()
    if "trace_id" in fills.columns and "trace_id" in signals.columns:
        # Take first signal per trace_id (signals may have duplicates)
        sig_dedup = signals.drop_duplicates(subset="trace_id", keep="first")
        sig_cols = ["trace_id", "model_prob", "edge_cents", "confidence", "strategy"]
        sig_cols = [c for c in sig_cols if c in sig_dedup.columns]
        merged = fills.merge(
            sig_dedup[sig_cols],
            on="trace_id",
            how="left",
        )
    else:
        merged = fills.copy()

    result["merged_fills"] = merged

    # Edge stats (from signals that matched fills)
    if "edge_cents" in merged.columns:
        edge = merged["edge_cents"].dropna()
        if len(edge) > 0:
            result["edge_avg"] = float(edge.mean())
            result["edge_median"] = float(edge.median())
            result["edge_min"] = float(edge.min())
            result["edge_max"] = float(edge.max())

    # Settlement outcomes
    if not settlements.empty:
        result["n_settlements"] = len(settlements)
        if "realized_pnl_cents" in settlements.columns:
            pnl_col = settlements["realized_pnl_cents"].dropna()
            wins = settlements[settlements["realized_pnl_cents"] > 0]
            losses = settlements[settlements["realized_pnl_cents"] <= 0]
            result["settlement_wins"] = len(wins)
            result["settlement_losses"] = len(losses)
            result["settlement_total_pnl"] = int(pnl_col.sum())
            result["settlement_avg_win"] = (
                float(wins["realized_pnl_cents"].mean()) if len(wins) else 0
            )
            result["settlement_avg_loss"] = (
                float(losses["realized_pnl_cents"].mean()) if len(losses) else 0
            )
            gross_profit = float(wins["realized_pnl_cents"].sum()) if len(wins) else 0
            gross_loss = abs(float(losses["realized_pnl_cents"].sum())) if len(losses) else 0
            result["profit_factor"] = gross_profit / gross_loss if gross_loss > 0 else float("inf")
    else:
        result["n_settlements"] = 0

    # Realized/unrealized from state
    result["realized_pnl_cents"] = state.get("realized_pnl_cents", 0)
    result["unrealized_pnl_cents"] = state.get("unrealized_pnl_cents", 0)
    result["trade_count"] = state.get("trade_count", 0)
    result["winning_trades"] = state.get("winning_trades", 0)

    # Cost analysis
    # Kalshi fee: 0.07 * p * (1-p) per contract per side (in dollars)
    # All prices in cents (1-99), so p = price_cents / 100
    p = fills["price_cents"] / 100.0
    total_fee_cents = float((0.07 * p * (1 - p) * 100 * fills["quantity"]).sum())

    # Slippage estimate: 1 cent per contract
    total_slippage_cents = float(fills["quantity"].sum())

    total_notional_cents = float((fills["price_cents"] * fills["quantity"]).sum())

    result["est_fees_cents"] = total_fee_cents
    result["est_slippage_cents"] = total_slippage_cents
    result["est_total_costs_cents"] = total_fee_cents + total_slippage_cents
    result["total_notional_cents"] = total_notional_cents
    result["cost_pct_notional"] = (
        (total_fee_cents + total_slippage_cents) / total_notional_cents * 100
        if total_notional_cents > 0
        else 0
    )

    return result


# ---------------------------------------------------------------------------
# 4. Calibration Analysis
# ---------------------------------------------------------------------------


def analyze_calibration(data: TradeLogData, merged_fills: pd.DataFrame) -> dict:
    """Calibration analysis: model probability vs market-implied probability."""
    result: dict[str, Any] = {}

    if merged_fills.empty or "model_prob" not in merged_fills.columns:
        result["n_calibration_points"] = 0
        result["bins"] = []
        return result

    cal = merged_fills.dropna(subset=["model_prob"]).copy()
    if cal.empty:
        result["n_calibration_points"] = 0
        result["bins"] = []
        return result

    # Market-implied probability from fill price
    # YES fill: market_implied = fill_price / 100
    # NO fill: market_implied = 1 - fill_price / 100
    cal["market_implied"] = cal.apply(
        lambda r: r["price_cents"] / 100.0 if r["side"] == "yes" else 1 - r["price_cents"] / 100.0,
        axis=1,
    )

    # Edge = model_prob - market_implied
    cal["edge"] = cal["model_prob"] - cal["market_implied"]

    result["n_calibration_points"] = len(cal)
    result["avg_model_prob"] = float(cal["model_prob"].mean())
    result["avg_market_implied"] = float(cal["market_implied"].mean())
    result["avg_edge"] = float(cal["edge"].mean())

    # Bin by model probability decile
    cal["prob_bin"] = pd.cut(
        cal["model_prob"],
        bins=np.arange(0, 1.1, 0.1),
        labels=[f"{i * 10}-{(i + 1) * 10}%" for i in range(10)],
        include_lowest=True,
    )
    bins = []
    for bin_label, group in cal.groupby("prob_bin", observed=True):
        bins.append(
            {
                "bin": str(bin_label),
                "count": len(group),
                "avg_model": float(group["model_prob"].mean()),
                "avg_market": float(group["market_implied"].mean()),
                "avg_edge": float(group["edge"].mean()),
            }
        )
    result["bins"] = bins

    # Settlement calibration (if any settlements have predicted_prob)
    settlements = data.settlements
    if not settlements.empty and "predicted_prob" in settlements.columns:
        sett_cal = settlements.dropna(subset=["predicted_prob"]).copy()
        if not sett_cal.empty:
            sett_items = []
            for _, row in sett_cal.iterrows():
                outcome = 1 if row.get("outcome_yes", False) else 0
                sett_items.append(
                    {
                        "contract_id": row.get("contract_id", ""),
                        "predicted_prob": float(row["predicted_prob"]),
                        "outcome": outcome,
                        "side": row.get("side", ""),
                        "entry_price_cents": row.get("entry_price_cents", 0),
                        "realized_pnl_cents": row.get("realized_pnl_cents", 0),
                    }
                )
            result["settlement_calibration"] = sett_items

    return result


# ---------------------------------------------------------------------------
# 5. Risk Analysis
# ---------------------------------------------------------------------------


def analyze_risk(data: TradeLogData) -> dict:
    """Analyze risk gate activity."""
    breaches = data.risk_breaches
    signals = data.signals

    total_signals = len(signals) + len(breaches)
    approved = len(signals)
    blocked = len(breaches)
    approval_rate = approved / total_signals * 100 if total_signals > 0 else 0

    # Count breaches by risk_layer
    layer_counts: Counter = Counter()
    if not breaches.empty:
        layer_col = "risk_layer" if "risk_layer" in breaches.columns else "layer"
        if layer_col in breaches.columns:
            for val in breaches[layer_col]:
                layer_counts[val] += 1

    return {
        "total_signals": total_signals,
        "approved": approved,
        "blocked": blocked,
        "approval_rate": approval_rate,
        "breach_by_layer": dict(layer_counts.most_common()),
    }


# ---------------------------------------------------------------------------
# 6. Rich Terminal Report
# ---------------------------------------------------------------------------


def _fmt_cents(cents: float | int) -> str:
    """Format cents as dollars."""
    return f"${cents / 100:,.2f}"


def _fmt_pct(pct: float) -> str:
    """Format percentage."""
    return f"{pct:+.2f}%" if pct != 0 else "0.00%"


def display_report(pnl: dict, trades: dict, cal: dict, risk: dict) -> None:
    """Display evaluation report using Rich."""
    # Header panel
    duration = pnl.get("duration_days", 0)
    start = pnl.get("start_date", "?")[:10]
    end = pnl.get("end_date", "?")[:10]
    ret = pnl.get("net_return_pct", 0)
    sharpe = pnl.get("sharpe", 0)
    max_dd = pnl.get("max_dd_pct", 0)
    snaps = pnl.get("n_snapshots", 0)
    fills = trades.get("n_fills", 0)
    setts = trades.get("n_settlements", 0)
    header_lines = [
        f"Duration: {duration:.1f} days  ({start} to {end})",
        f"Return: {ret:+.2f}%   Sharpe: {sharpe:.2f}"
        f"   Max DD: {max_dd:.2f}%",
        f"Snapshots: {snaps:,}   Fills: {fills}"
        f"   Settlements: {setts}",
    ]
    console.print(
        Panel(
            "\n".join(header_lines),
            title="[bold]Paper Trading Evaluation[/bold]",
            border_style="blue",
        )
    )

    # Table 1: P&L Summary
    t1 = Table(title="P&L Summary", show_header=True, header_style="bold cyan")
    t1.add_column("Metric", style="dim")
    t1.add_column("Value", justify="right")
    t1.add_row("Initial Equity", _fmt_cents(pnl.get("initial_equity_cents", 0)))
    t1.add_row("Current Equity", _fmt_cents(pnl.get("current_equity_cents", 0)))
    t1.add_row("Net Return", _fmt_pct(pnl.get("net_return_pct", 0)))
    t1.add_row("Annualized Return", _fmt_pct(pnl.get("annual_return_pct", 0)))
    t1.add_row("Sharpe Ratio", f"{pnl.get('sharpe', 0):.3f}")
    t1.add_row("Max Drawdown", f"{pnl.get('max_dd_pct', 0):.2f}%")
    t1.add_row(
        "  Peak → Trough", f"{pnl.get('peak_date', '?')[:10]} → {pnl.get('trough_date', '?')[:10]}"
    )
    t1.add_row("Calmar Ratio", f"{pnl.get('calmar', 0):.3f}")
    t1.add_row(
        "Win Days / Loss Days / Flat",
        f"{pnl.get('win_days', 0)} / {pnl.get('loss_days', 0)} / {pnl.get('flat_days', 0)}",
    )
    console.print(t1)
    console.print()

    # Table 2: Trade Statistics
    t2 = Table(title="Trade Statistics", show_header=True, header_style="bold cyan")
    t2.add_column("Metric", style="dim")
    t2.add_column("Value", justify="right")
    t2.add_row("Total Fills", str(trades.get("n_fills", 0)))
    t2.add_row("Total Contracts", f"{trades.get('total_contracts', 0):,}")
    t2.add_row("Avg Fill Price", f"{trades.get('avg_fill_price', 0):.1f}c")
    t2.add_row(
        "YES Fills / NO Fills", f"{trades.get('yes_fills', 0)} / {trades.get('no_fills', 0)}"
    )
    t2.add_row(
        "YES Contracts / NO Contracts",
        f"{trades.get('yes_contracts', 0):,} / {trades.get('no_contracts', 0):,}",
    )
    if "edge_avg" in trades:
        t2.add_row(
            "Edge (avg / median)", f"{trades['edge_avg']:.1f}c / {trades['edge_median']:.1f}c"
        )
        t2.add_row("Edge (min / max)", f"{trades['edge_min']:.1f}c / {trades['edge_max']:.1f}c")
    t2.add_row("Realized P&L", _fmt_cents(trades.get("realized_pnl_cents", 0)))
    t2.add_row("Unrealized P&L", _fmt_cents(trades.get("unrealized_pnl_cents", 0)))
    t2.add_row("State Trade Count", str(trades.get("trade_count", 0)))
    t2.add_row("State Winning Trades", str(trades.get("winning_trades", 0)))
    if trades.get("trade_count", 0) > 0:
        win_rate = trades["winning_trades"] / trades["trade_count"] * 100
        t2.add_row("Win Rate (state)", f"{win_rate:.1f}%")
    console.print(t2)
    console.print()

    # Table 3: Settlements
    t3 = Table(title="Settlements", show_header=True, header_style="bold cyan")
    t3.add_column("Metric", style="dim")
    t3.add_column("Value", justify="right")
    n_sett = trades.get("n_settlements", 0)
    if n_sett > 0:
        t3.add_row("Settled Contracts", str(n_sett))
        t3.add_row(
            "Wins / Losses",
            f"{trades.get('settlement_wins', 0)} / {trades.get('settlement_losses', 0)}",
        )
        t3.add_row("Total Settlement P&L", _fmt_cents(trades.get("settlement_total_pnl", 0)))
        t3.add_row("Avg Win", _fmt_cents(trades.get("settlement_avg_win", 0)))
        t3.add_row("Avg Loss", _fmt_cents(trades.get("settlement_avg_loss", 0)))
        pf = trades.get("profit_factor", 0)
        t3.add_row("Profit Factor", f"{pf:.2f}" if pf != float("inf") else "inf")
    else:
        t3.add_row("Status", "[dim]No settlements yet[/dim]")
    console.print(t3)
    console.print()

    # Table 4: Cost Analysis
    t4 = Table(title="Cost Analysis (Estimated)", show_header=True, header_style="bold cyan")
    t4.add_column("Metric", style="dim")
    t4.add_column("Value", justify="right")
    t4.add_row("Est. Fees (Kalshi 7%)", _fmt_cents(trades.get("est_fees_cents", 0)))
    t4.add_row("Est. Slippage (1c/contract)", _fmt_cents(trades.get("est_slippage_cents", 0)))
    t4.add_row("Est. Total Costs", _fmt_cents(trades.get("est_total_costs_cents", 0)))
    t4.add_row("Total Notional", _fmt_cents(trades.get("total_notional_cents", 0)))
    t4.add_row("Cost % of Notional", f"{trades.get('cost_pct_notional', 0):.2f}%")
    console.print(t4)
    console.print()

    # Table 5: Calibration Bins
    bins = cal.get("bins", [])
    if bins:
        t5 = Table(
            title="Calibration by Probability Bin", show_header=True, header_style="bold cyan"
        )
        t5.add_column("Prob Bin", style="dim")
        t5.add_column("Count", justify="right")
        t5.add_column("Avg Model", justify="right")
        t5.add_column("Avg Market", justify="right")
        t5.add_column("Avg Edge", justify="right")
        for b in bins:
            edge_val = b["avg_edge"]
            edge_style = "green" if edge_val > 0 else "red" if edge_val < 0 else "dim"
            t5.add_row(
                b["bin"],
                str(b["count"]),
                f"{b['avg_model']:.3f}",
                f"{b['avg_market']:.3f}",
                Text(f"{edge_val:+.3f}", style=edge_style),
            )
        console.print(t5)
    else:
        console.print("[dim]No calibration data available.[/dim]")

    # Settlement calibration detail
    sett_cal = cal.get("settlement_calibration", [])
    if sett_cal:
        console.print()
        t5b = Table(
            title="Settlement Calibration Detail", show_header=True, header_style="bold cyan"
        )
        t5b.add_column("Contract", style="dim", max_width=35)
        t5b.add_column("Side")
        t5b.add_column("Predicted", justify="right")
        t5b.add_column("Outcome", justify="right")
        t5b.add_column("Entry", justify="right")
        t5b.add_column("P&L", justify="right")
        for item in sett_cal:
            outcome_str = "[green]YES[/green]" if item["outcome"] == 1 else "[red]NO[/red]"
            t5b.add_row(
                item["contract_id"],
                item["side"],
                f"{item['predicted_prob']:.3f}",
                outcome_str,
                f"{item['entry_price_cents']}c",
                _fmt_cents(item["realized_pnl_cents"]),
            )
        console.print(t5b)
    console.print()

    # Table 6: Risk Gate Activity
    t6 = Table(title="Risk Gate Activity", show_header=True, header_style="bold cyan")
    t6.add_column("Metric", style="dim")
    t6.add_column("Value", justify="right")
    t6.add_row("Total Signals", f"{risk.get('total_signals', 0):,}")
    t6.add_row("Approved", f"{risk.get('approved', 0):,}")
    t6.add_row("Blocked", f"{risk.get('blocked', 0):,}")
    t6.add_row("Approval Rate", f"{risk.get('approval_rate', 0):.1f}%")
    console.print(t6)

    breach_layers = risk.get("breach_by_layer", {})
    if breach_layers:
        console.print()
        t6b = Table(
            title="Breach by Risk Layer (Top 5)", show_header=True, header_style="bold cyan"
        )
        t6b.add_column("Layer", style="dim")
        t6b.add_column("Count", justify="right")
        t6b.add_column("% of Blocks", justify="right")
        total_blocked = risk.get("blocked", 1)
        for layer, count in sorted(breach_layers.items(), key=lambda x: -x[1])[:5]:
            pct = count / total_blocked * 100 if total_blocked > 0 else 0
            t6b.add_row(str(layer), f"{count:,}", f"{pct:.1f}%")
        console.print(t6b)

    console.print()


# ---------------------------------------------------------------------------
# 7. JSON Export + CLI
# ---------------------------------------------------------------------------


def _make_serializable(obj: Any) -> Any:
    """Recursively strip non-JSON-serializable objects."""
    if isinstance(obj, dict):
        return {
            k: _make_serializable(v)
            for k, v in obj.items()
            if not isinstance(v, (pd.DataFrame, pd.Series))
        }
    if isinstance(obj, (list, tuple)):
        return [_make_serializable(item) for item in obj]
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        return float(obj)
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, float) and (math.isinf(obj) or math.isnan(obj)):
        return str(obj)
    if isinstance(obj, (datetime,)):
        return obj.isoformat()
    if isinstance(obj, pd.Timestamp):
        return obj.isoformat()
    return obj


def export_report(pnl: dict, trades: dict, cal: dict, risk: dict, export_dir: str) -> None:
    """Export report data as JSON files."""
    out = Path(export_dir)
    out.mkdir(parents=True, exist_ok=True)

    sections = {
        "pnl.json": pnl,
        "trades.json": trades,
        "calibration.json": cal,
        "risk.json": risk,
    }

    for filename, data in sections.items():
        cleaned = _make_serializable(data)
        path = out / filename
        with open(path, "w") as f:
            json.dump(cleaned, f, indent=2, default=str)
        console.print(f"  Exported {path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Paper trading evaluation report")
    parser.add_argument("--state", required=True, help="Path to paper state JSON")
    parser.add_argument("--log", required=True, help="Path to trades JSONL")
    parser.add_argument("--export", default=None, help="Optional directory to export JSON reports")
    args = parser.parse_args()

    # Validate inputs
    if not Path(args.state).exists():
        console.print(f"[red]State file not found: {args.state}[/red]")
        sys.exit(1)
    if not Path(args.log).exists():
        console.print(f"[red]Log file not found: {args.log}[/red]")
        sys.exit(1)

    console.print("[bold]Loading data...[/bold]")
    data = load_trade_log(args.log)
    state = load_state(args.state)

    console.print(
        f"  Signals: {len(data.signals):,}  Fills: {len(data.fills):,}  "
        f"Settlements: {len(data.settlements):,}  Equity snapshots: {len(data.equity):,}  "
        f"Risk breaches: {len(data.risk_breaches):,}"
    )
    console.print()

    console.print("[bold]Analyzing P&L...[/bold]")
    pnl = analyze_pnl(state)

    console.print("[bold]Analyzing trades...[/bold]")
    trades = analyze_trades(data, state)
    merged_fills = trades.pop("merged_fills", pd.DataFrame())

    console.print("[bold]Analyzing calibration...[/bold]")
    cal = analyze_calibration(data, merged_fills)

    console.print("[bold]Analyzing risk gates...[/bold]")
    risk = analyze_risk(data)

    console.print()
    display_report(pnl, trades, cal, risk)

    if args.export:
        console.print(f"[bold]Exporting to {args.export}...[/bold]")
        export_report(pnl, trades, cal, risk, args.export)
        console.print("[green]Export complete.[/green]")


if __name__ == "__main__":
    main()
