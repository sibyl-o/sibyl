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
import re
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
    result: dict[str, Any] = json.loads(p.read_text())
    return result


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


def _extract_asset(contract_id: str) -> str:
    """Extract asset symbol (BTC/ETH) from a contract ID."""
    m = re.match(r"KX(BTC|ETH)", contract_id, re.IGNORECASE)
    return m.group(1).upper() if m else "OTHER"


def _compute_per_asset(
    fills: list[dict[str, Any]],
    signals: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Group P&L and signal counts by asset."""
    assets: dict[str, dict[str, Any]] = {}

    for f in fills:
        data = f.get("data", {})
        cid = data.get("contract_id", "")
        asset = _extract_asset(cid)
        if asset not in assets:
            assets[asset] = {"realized_pnl_cents": 0, "fill_count": 0, "signal_count": 0}
        assets[asset]["fill_count"] += 1
        assets[asset]["realized_pnl_cents"] += data.get("pnl_cents", 0)

    for s in signals:
        data = s.get("data", {})
        cid = data.get("contract_id", "")
        asset = _extract_asset(cid)
        if asset not in assets:
            assets[asset] = {"realized_pnl_cents": 0, "fill_count": 0, "signal_count": 0}
        assets[asset]["signal_count"] += 1

    return assets


def _compute_daily_pnl(
    events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compute daily equity changes from equity_snapshot events."""
    snapshots = [e for e in events if e.get("event") == "equity_snapshot"]
    if not snapshots:
        return []

    by_date: dict[str, list[dict]] = {}
    for s in snapshots:
        ts = s.get("timestamp", "")
        try:
            dt = datetime.fromisoformat(ts)
            date_str = dt.strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            continue
        by_date.setdefault(date_str, []).append(s)

    days = []
    prev_equity = None
    cumulative = 0.0
    for date_str in sorted(by_date.keys()):
        day_snaps = by_date[date_str]
        first_equity = day_snaps[0].get("data", {}).get("equity_cents", 0)
        last_equity = day_snaps[-1].get("data", {}).get("equity_cents", 0)

        if prev_equity is not None:
            daily_return = (last_equity - prev_equity) / prev_equity * 100 if prev_equity else 0.0
        else:
            daily_return = (
                (last_equity - first_equity) / first_equity * 100 if first_equity else 0.0
            )

        cumulative += daily_return
        days.append({
            "date": date_str,
            "equity_cents": last_equity,
            "daily_return_pct": round(daily_return, 3),
            "cumulative_return_pct": round(cumulative, 3),
        })
        prev_equity = last_equity

    return days


def _compute_calibration(
    events: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Compute calibration bins from settlement events.

    Returns None if no settlement events exist.
    """
    settlements = [e for e in events if e.get("event") == "settlement"]
    if not settlements:
        return None

    # 10 bins: 0-10%, 10-20%, ..., 90-100%
    bins: dict[str, list[tuple[float, int]]] = {}
    for s in settlements:
        data = s.get("data", {})
        pred = data.get("predicted_prob")
        if pred is None:
            continue
        outcome = 1 if data.get("outcome_yes", False) else 0
        bucket = min(int(pred * 10), 9)  # 0-9
        label = f"{bucket * 10}-{(bucket + 1) * 10}%"
        bins.setdefault(label, []).append((pred, outcome))

    if not bins:
        return None

    bucket_stats = []
    total_ece = 0.0
    total_n = sum(len(v) for v in bins.values())

    for label in sorted(bins.keys()):
        pairs = bins[label]
        n = len(pairs)
        mean_pred = sum(p for p, _ in pairs) / n
        mean_actual = sum(o for _, o in pairs) / n
        total_ece += n * abs(mean_pred - mean_actual)
        bucket_stats.append({
            "bucket": label,
            "count": n,
            "mean_predicted": round(mean_pred, 4),
            "mean_actual": round(mean_actual, 4),
        })

    ece = total_ece / total_n if total_n > 0 else 0.0

    return {
        "buckets": bucket_stats,
        "ece": round(ece, 4),
        "total_settlements": total_n,
    }


def _compute_risk_stats(
    risk_breaches: list[dict[str, Any]],
) -> dict[str, int]:
    """Count risk breaches by layer."""
    by_layer: dict[str, int] = {}
    for r in risk_breaches:
        data = r.get("data", {})
        layer = data.get("layer", "unknown")
        by_layer[layer] = by_layer.get(layer, 0) + 1
    return by_layer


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
        first_event_time, last_event_time, duration_hours,
        per_asset, daily_pnl, calibration, risk_stats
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

    # Per-asset P&L
    result["per_asset"] = _compute_per_asset(fills, signals)

    # Daily P&L table
    result["daily_pnl"] = _compute_daily_pnl(events)

    # Calibration analysis (from settlement events)
    result["calibration"] = _compute_calibration(events)

    # Risk filter stats
    result["risk_stats"] = _compute_risk_stats(risk_breaches)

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

    # Per-asset P&L
    per_asset = summary.get("per_asset", {})
    if per_asset:
        lines.append("-" * 50)
        lines.append("Per-Asset P&L:")
        for asset in sorted(per_asset.keys()):
            a = per_asset[asset]
            pnl = a.get("realized_pnl_cents", 0)
            lines.append(
                f"  {asset:>5s}: {pnl / 100:+8.2f}  "
                f"fills={a.get('fill_count', 0)}  "
                f"signals={a.get('signal_count', 0)}"
            )

    lines.append("-" * 50)

    n_pos = summary.get("open_positions", 0)
    lines.append(f"Open positions: {n_pos}")
    for cid, details in summary.get("position_details", {}).items():
        lines.append(f"  {cid}: {details['side']} x{details['quantity']}")

    # Daily P&L
    daily_pnl = summary.get("daily_pnl", [])
    if daily_pnl:
        lines.append("-" * 50)
        lines.append("Daily P&L:")
        lines.append(f"  {'Date':<12s} {'Equity':>10s} {'Daily':>8s} {'Cumul':>8s}")
        for day in daily_pnl:
            lines.append(
                f"  {day['date']:<12s} "
                f"${day['equity_cents'] / 100:>9.2f} "
                f"{day['daily_return_pct']:>+7.2f}% "
                f"{day['cumulative_return_pct']:>+7.2f}%"
            )

    # Calibration
    calibration = summary.get("calibration")
    if calibration:
        lines.append("-" * 50)
        lines.append(f"Calibration (ECE: {calibration['ece']:.4f}, "
                      f"n={calibration['total_settlements']}):")
        lines.append(f"  {'Bucket':<10s} {'Count':>5s} {'Predicted':>10s} {'Actual':>8s}")
        for b in calibration["buckets"]:
            lines.append(
                f"  {b['bucket']:<10s} {b['count']:>5d} "
                f"{b['mean_predicted']:>10.4f} {b['mean_actual']:>8.4f}"
            )

    # Risk filter stats
    risk_stats = summary.get("risk_stats", {})
    if risk_stats:
        lines.append("-" * 50)
        lines.append("Risk Filters:")
        for layer in sorted(risk_stats.keys()):
            lines.append(f"  {layer}: {risk_stats[layer]} blocked")

    duration = summary.get("duration_hours", 0.0)
    if duration > 0:
        lines.append("-" * 50)
        first = summary.get("first_event_time", "?")
        last = summary.get("last_event_time", "?")
        lines.append(f"Duration:   {duration:.1f}h  ({first} -> {last})")

    lines.append("=" * 50)
    return "\n".join(lines)
