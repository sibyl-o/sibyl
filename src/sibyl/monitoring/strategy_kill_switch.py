"""Per-strategy kill-switch automation (post-hail-mary item #3).

Checks per-strategy realized drawdown over a rolling window and writes a
halt file the orchestrators read at startup. Alerts Slack on trip.

State shape
-----------
``data/kill_switches/{strategy}.halted`` — existence = strategy halted.
Contains a single JSON object:
    {"halted_at": "...", "reason": "dd_exceeded=15.3%", "cleared_at": null}

Orchestrators (funding_orchestrator, put_write_orchestrator) can call
``is_halted(strategy)`` at the start of each cycle. If True, skip the
cycle entirely.

The CLI command ``sibyl rec clear-halt <strategy> [--reason]`` lets the
operator acknowledge + reset the halt manually.

Usage (systemd):
    sibyl kill-switches check    # run every 15 min via timer

Design choices:
- DD computed over the realized PnL series of FILLED recs in the last
  ``window_days`` (default 30). This is strategy-level, not per-trade.
- Trip threshold per strategy pulled from a config dict; default 10%
  for all.
- Once tripped, halt persists until operator clears — matches the
  operator's stated preference (manual review > full automation).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.monitoring.recommendations import RecommendationQueue

logger = logging.getLogger(__name__)


# Per-strategy DD trip thresholds. Starting point; operator tunes live.
DEFAULT_TRIP_THRESHOLDS = {
    "put_write": 0.12,  # 12% — consistent with PutWriteConfig.max_drawdown_pct
    "funding_harvest": 0.05,  # 5%  — funding arb should be low-DD by construction
    "festina": 0.15,  # 15% — equity sleeve higher tolerance
}

DEFAULT_WINDOW_DAYS = 30


def _halt_dir() -> Path:
    # Same root-walk trick as the rec queue.
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        return Path(env) / "kill_switches"
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data" / "kill_switches"
        cur = cur.parent
    return Path.cwd() / "data" / "kill_switches"


@dataclass
class KillSwitchStatus:
    strategy: str
    halted: bool
    tripped_dd_pct: float
    threshold_pct: float
    n_trades_in_window: int
    reason: str = ""


def _halt_path(strategy: str) -> Path:
    d = _halt_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{strategy}.halted"


def is_halted(strategy: str) -> bool:
    return _halt_path(strategy).exists()


def halt_file(strategy: str, reason: str) -> None:
    payload = {
        "strategy": strategy,
        "halted_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "reason": reason,
        "cleared_at": None,
    }
    _halt_path(strategy).write_text(json.dumps(payload, indent=2))
    logger.warning("kill-switch tripped: %s — %s", strategy, reason)


def clear_halt(strategy: str, reason: str = "operator_cleared") -> bool:
    path = _halt_path(strategy)
    if not path.exists():
        return False
    # Rename (rather than delete) so history is auditable.
    archived = path.parent / f"{strategy}.cleared.{int(datetime.now(UTC).timestamp())}"
    path.rename(archived)
    logger.info("kill-switch cleared: %s — %s", strategy, reason)
    return True


def compute_window_dd(
    strategy: str,
    *,
    queue: RecommendationQueue | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    bankroll_usd: float = 100_000.0,
    now: datetime | None = None,
) -> tuple[float, int]:
    """Realized drawdown within the last ``window_days`` for a strategy.

    Returns (dd_pct, n_trades). DD computed on the cumulative PnL
    time-series of FILLED recs. Peak-to-trough within the window.
    """
    q = queue or RecommendationQueue()
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=window_days)
    # Filter: filled recs for this strategy within the window.
    filled: list[tuple[datetime, int]] = []
    for rec in q.current_state().values():
        if rec.strategy != strategy or rec.status != "filled":
            continue
        try:
            ts = datetime.strptime(rec.updated_at, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        except (ValueError, TypeError):
            continue
        if ts < cutoff:
            continue
        filled.append((ts, rec.realized_pnl_cents))
    if not filled:
        return 0.0, 0
    filled.sort(key=lambda x: x[0])

    cum = 0
    peak = 0
    worst_dd = 0.0
    for _, p in filled:
        cum += p
        peak = max(peak, cum)
        dd = (peak - cum) / (bankroll_usd * 100.0)  # cents → decimal
        worst_dd = max(worst_dd, dd)
    return worst_dd, len(filled)


def check_all(
    *,
    queue: RecommendationQueue | None = None,
    thresholds: dict[str, float] | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    bankroll_usd: float = 100_000.0,
) -> list[KillSwitchStatus]:
    """Run the kill-switch check for all known strategies. Trips + returns statuses."""
    thr = thresholds or DEFAULT_TRIP_THRESHOLDS
    out: list[KillSwitchStatus] = []
    for strategy, threshold in thr.items():
        dd, n = compute_window_dd(
            strategy,
            queue=queue,
            window_days=window_days,
            bankroll_usd=bankroll_usd,
        )
        tripped = dd > threshold and n > 0
        already_halted = is_halted(strategy)
        status = KillSwitchStatus(
            strategy=strategy,
            halted=already_halted or tripped,
            tripped_dd_pct=dd,
            threshold_pct=threshold,
            n_trades_in_window=n,
        )
        if tripped and not already_halted:
            reason = f"dd={dd * 100:.1f}% > {threshold * 100:.0f}% over {window_days}d ({n} trades)"
            halt_file(strategy, reason)
            status.reason = reason
            _post_slack_alert(strategy, reason)
        elif already_halted:
            status.reason = "previously halted; awaiting operator clear"
        out.append(status)
    return out


def _post_slack_alert(strategy: str, reason: str) -> None:
    """Best-effort Slack alert. Never raises."""
    url = os.environ.get("SLACK_WEBHOOK_URL", "")
    if not url:
        return
    try:
        import urllib.request

        msg = (
            f":rotating_light: *KILL-SWITCH TRIPPED* — `{strategy}`\n"
            f"Reason: {reason}\n"
            f"Orchestrator halted. Review + clear with:\n"
            f"```\nsibyl kill-switches clear {strategy}\n```"
        )
        body = json.dumps({"text": msg}).encode()
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as exc:  # noqa: BLE001
        logger.warning("kill-switch slack post failed: %s", exc)
