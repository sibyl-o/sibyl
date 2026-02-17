"""Performance reporting for paper/live trading sessions.

Reads PnL checkpoint (JSON) and trade logs (JSONL) to produce
a summary report with equity, return %, win rate, and position details.

Usage:
    from sibyl.monitoring.report import load_checkpoint, load_trade_log, summarize

    cp = load_checkpoint("data/paper_state.json")
    events = load_trade_log("logs/trades.jsonl")
    summary = summarize(cp, events)
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any


def load_checkpoint(path: str | Path) -> dict[str, Any]:
    """Load a PnL tracker checkpoint file.

    Returns:
        Checkpoint dict with keys: initial_equity_cents, cash_cents,
        realized_pnl_cents, unrealized_pnl_cents, positions, etc.

    Raises:
        FileNotFoundError: If checkpoint file does not exist.
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Checkpoint not found: {p}")
    return json.loads(p.read_text())


def load_trade_log(
    path: str | Path, *, last_n: int = 0,
) -> list[dict[str, Any]]:
    """Load JSONL trade log entries.

    Args:
        path: Path to trades.jsonl file.
        last_n: If > 0, return only the last N entries.

    Returns:
        List of event dicts (each has "timestamp", "event", "data").
    """
    p = Path(path)
    if not p.is_file():
        return []

    entries: list[dict[str, Any]] = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    if last_n > 0:
        entries = entries[-last_n:]
    return entries


def summarize(
    checkpoint: dict[str, Any] | None,
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute summary metrics from checkpoint + trade events.

    Returns dict with:
        equity_cents, initial_equity_cents, return_pct,
        realized_pnl_cents, unrealized_pnl_cents,
        trade_count, winning_trades, win_rate,
        open_positions (count), fills (list of fill events),
        first_event_time, last_event_time, duration_hours
    """
    result: dict[str, Any] = {}

    # From checkpoint
    if checkpoint:
        initial = checkpoint.get("initial_equity_cents", 0)
        cash = checkpoint.get("cash_cents", 0)
        realized = checkpoint.get("realized_pnl_cents", 0)
        unrealized = checkpoint.get("unrealized_pnl_cents", 0)
        equity = initial + realized + unrealized

        result["initial_equity_cents"] = initial
        result["equity_cents"] = equity
        result["cash_cents"] = cash
        result["realized_pnl_cents"] = realized
        result["unrealized_pnl_cents"] = unrealized
        result["return_pct"] = (equity - initial) / initial * 100 if initial else 0.0

        trade_count = checkpoint.get("trade_count", 0)
        winning = checkpoint.get("winning_trades", 0)
        result["trade_count"] = trade_count
        result["winning_trades"] = winning
        result["win_rate"] = winning / trade_count if trade_count > 0 else 0.0

        positions = checkpoint.get("positions", {})
        result["open_positions"] = len(positions)
        result["position_details"] = {
            cid: {"side": p["side"], "quantity": p["quantity"]}
            for cid, p in positions.items()
            if p.get("quantity", 0) > 0
        }
    else:
        result["initial_equity_cents"] = 0
        result["equity_cents"] = 0
        result["return_pct"] = 0.0
        result["trade_count"] = 0
        result["winning_trades"] = 0
        result["win_rate"] = 0.0
        result["open_positions"] = 0
        result["position_details"] = {}

    # From events
    fills = [e for e in events if e.get("event") == "fill"]
    signals = [e for e in events if e.get("event") == "signal"]
    risk_breaches = [e for e in events if e.get("event") == "risk_breach"]

    result["fill_count"] = len(fills)
    result["signal_count"] = len(signals)
    result["risk_breach_count"] = len(risk_breaches)

    # Compute average win/loss from fill PnL data
    pnl_fills = [
        f["data"]["pnl_cents"]
        for f in fills
        if f.get("data", {}).get("pnl_cents")
    ]
    if pnl_fills:
        wins = [p for p in pnl_fills if p > 0]
        losses = [p for p in pnl_fills if p < 0]
        result["avg_win_cents"] = sum(wins) / len(wins) if wins else 0.0
        result["avg_loss_cents"] = sum(losses) / len(losses) if losses else 0.0
    else:
        result["avg_win_cents"] = 0.0
        result["avg_loss_cents"] = 0.0

    # Time span
    timestamps = []
    for e in events:
        ts = e.get("timestamp")
        if ts:
            try:
                timestamps.append(datetime.fromisoformat(ts))
            except (ValueError, TypeError):
                pass

    if timestamps:
        result["first_event_time"] = min(timestamps).isoformat()
        result["last_event_time"] = max(timestamps).isoformat()
        span = max(timestamps) - min(timestamps)
        result["duration_hours"] = span.total_seconds() / 3600
    else:
        result["first_event_time"] = None
        result["last_event_time"] = None
        result["duration_hours"] = 0.0

    return result


def format_report(summary: dict[str, Any]) -> str:
    """Format summary dict as a human-readable report string.

    Uses plain text (no Rich markup) for portability.
    """
    lines = [
        "=" * 50,
        "Sibyl Paper Trading Report",
        "=" * 50,
    ]

    equity = summary.get("equity_cents", 0)
    initial = summary.get("initial_equity_cents", 0)
    ret = summary.get("return_pct", 0.0)

    lines.append(f"Equity:     ${equity / 100:.2f}  (initial: ${initial / 100:.2f})")
    lines.append(f"Return:     {ret:+.2f}%")
    lines.append(
        f"Realized:   {summary.get('realized_pnl_cents', 0) / 100:+.2f}  "
        f"Unrealized: {summary.get('unrealized_pnl_cents', 0) / 100:+.2f}"
    )

    lines.append("-" * 50)

    trade_count = summary.get("trade_count", 0)
    win_rate = summary.get("win_rate", 0.0)
    lines.append(
        f"Trades:     {trade_count}  "
        f"Win rate: {win_rate:.1%}"
    )
    lines.append(
        f"Fills:      {summary.get('fill_count', 0)}  "
        f"Signals: {summary.get('signal_count', 0)}  "
        f"Blocked: {summary.get('risk_breach_count', 0)}"
    )

    avg_win = summary.get("avg_win_cents", 0.0)
    avg_loss = summary.get("avg_loss_cents", 0.0)
    if avg_win or avg_loss:
        lines.append(
            f"Avg win:    {avg_win / 100:+.2f}  "
            f"Avg loss: {avg_loss / 100:+.2f}"
        )

    lines.append("-" * 50)

    n_pos = summary.get("open_positions", 0)
    lines.append(f"Open positions: {n_pos}")
    for cid, details in summary.get("position_details", {}).items():
        lines.append(f"  {cid}: {details['side']} x{details['quantity']}")

    duration = summary.get("duration_hours", 0.0)
    if duration > 0:
        lines.append("-" * 50)
        first = summary.get("first_event_time", "?")
        last = summary.get("last_event_time", "?")
        lines.append(f"Duration:   {duration:.1f}h  ({first} → {last})")

    lines.append("=" * 50)
    return "\n".join(lines)
