"""Autonomous paper trading monitor.

Reads trade logs (JSONL via LogQueryEngine), evaluates rules, and writes
config overrides to auto-tune paper trading parameters. Designed to run
as a periodic oneshot (``sibyl monitor check``, triggered by systemd timer).

Architecture::

    Paper Trading (persistent)
      │ writes → logs/trading/trades.jsonl (TradeLogger JSONL)
      │ writes → data/paper_state.json (PnLTracker checkpoint)
      │
      ▼
    PaperMonitorEngine (sibyl monitor check, every 30 min)
      │
      ├─ collect_readings():  LogQueryEngine queries + checkpoint JSON
      ├─ evaluate_rules():    deterministic rules → actions
      ├─ execute():           ConfigAdjuster writes overrides + experiment log
      └─ report():            Rich console summary

Usage::

    engine = PaperMonitorEngine(
        log_dir="logs/trading",
        checkpoint_path="data/paper_state.json",
        monitor_config=MonitorConfig(),
    )
    result = engine.run_cycle(dry_run=False)
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.config.schema import MonitorConfig
from sibyl.monitoring.config_adjuster import ConfigAdjuster

logger = logging.getLogger(__name__)


@dataclass
class MonitorReading:
    """Snapshot of trading state from logs and checkpoint."""

    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))

    # From LogQueryEngine queries
    total_signals: int = 0
    approved_signals: int = 0
    total_fills: int = 0
    total_settlements: int = 0
    wins: int = 0
    losses: int = 0
    win_rate: float = 0.0
    daily_pnl_cents: int = 0
    consecutive_losses: int = 0
    settlement_errors: list[float] = field(default_factory=list)

    # From checkpoint JSON
    equity_cents: int = 0
    peak_equity_cents: int = 0
    kill_switch_active: bool = False
    open_positions: int = 0

    # Derived
    daily_loss_pct: float = 0.0
    drawdown_pct: float = 0.0


@dataclass
class RuleResult:
    """Outcome of a single rule evaluation."""

    rule_name: str
    triggered: bool
    action: str = ""  # e.g., "increase_min_edge", "scale_kelly", "pause", "alert"
    detail: str = ""
    adjustment_key: str = ""
    adjustment_value: Any = None


@dataclass
class CycleResult:
    """Full cycle output (reading + rules + actions)."""

    reading: MonitorReading
    rules: list[RuleResult] = field(default_factory=list)
    actions_taken: list[str] = field(default_factory=list)
    dry_run: bool = False

    @property
    def any_triggered(self) -> bool:
        return any(r.triggered for r in self.rules)

    def to_dict(self) -> dict[str, Any]:
        """Serialize for experiment log (JSONL)."""
        return {
            "timestamp": self.reading.timestamp.isoformat(),
            "dry_run": self.dry_run,
            "reading": {
                "total_signals": self.reading.total_signals,
                "total_fills": self.reading.total_fills,
                "total_settlements": self.reading.total_settlements,
                "wins": self.reading.wins,
                "losses": self.reading.losses,
                "win_rate": self.reading.win_rate,
                "daily_pnl_cents": self.reading.daily_pnl_cents,
                "consecutive_losses": self.reading.consecutive_losses,
                "equity_cents": self.reading.equity_cents,
                "kill_switch_active": self.reading.kill_switch_active,
                "daily_loss_pct": self.reading.daily_loss_pct,
                "drawdown_pct": self.reading.drawdown_pct,
            },
            "rules": [
                {
                    "rule": r.rule_name,
                    "triggered": r.triggered,
                    "action": r.action,
                    "detail": r.detail,
                }
                for r in self.rules
            ],
            "actions_taken": self.actions_taken,
        }


class PaperMonitorEngine:
    """Autonomous paper trading monitor.

    Runs a collect→evaluate→execute cycle using LogQueryEngine for data
    and ConfigAdjuster for config overrides. Fully idempotent: all state
    is derived from JSONL logs and checkpoint file.
    """

    def __init__(
        self,
        log_dir: str = "logs/trading",
        checkpoint_path: str = "data/paper_state.json",
        monitor_config: MonitorConfig | None = None,
    ) -> None:
        self._log_dir = log_dir
        self._checkpoint_path = Path(checkpoint_path)
        self._config = monitor_config or MonitorConfig()
        self._adjuster = ConfigAdjuster(self._config.overrides_path)
        self._experiment_log = Path(self._config.experiment_log_path)

    def run_cycle(self, *, dry_run: bool = False) -> CycleResult:
        """Run one monitor cycle: collect → evaluate → execute.

        Args:
            dry_run: If True, evaluate rules but don't write overrides.

        Returns:
            CycleResult with all readings, rules, and actions.
        """
        reading = self.collect_readings()
        rules = self.evaluate_rules(reading)
        result = CycleResult(reading=reading, rules=rules, dry_run=dry_run)

        if not dry_run:
            result.actions_taken = self._execute(rules)

        # Always log the cycle result
        self._log_cycle(result)

        return result

    def collect_readings(self) -> MonitorReading:
        """Collect all readings from trade logs and checkpoint."""
        reading = MonitorReading()

        # Query trade logs via LogQueryEngine (DuckDB over JSONL)
        try:
            self._collect_from_logs(reading)
        except Exception:
            logger.warning("Failed to query trade logs", exc_info=True)

        # Read checkpoint JSON
        try:
            self._collect_from_checkpoint(reading)
        except Exception:
            logger.warning("Failed to read checkpoint", exc_info=True)

        # Compute derived metrics
        if reading.peak_equity_cents > 0:
            reading.drawdown_pct = 1.0 - reading.equity_cents / reading.peak_equity_cents
        if reading.equity_cents > 0 and reading.daily_pnl_cents < 0:
            reading.daily_loss_pct = abs(reading.daily_pnl_cents) / reading.equity_cents

        return reading

    def evaluate_rules(self, reading: MonitorReading) -> list[RuleResult]:
        """Evaluate all monitor rules against current readings."""
        rules: list[RuleResult] = []

        # Rule 1: Daily loss > 5% → PAUSE (requires >= 5 settlements to avoid
        # a single losing trade pausing the system)
        has_enough_data = reading.total_settlements >= 5
        triggered = has_enough_data and reading.daily_loss_pct > 0.05
        rules.append(
            RuleResult(
                rule_name="daily_loss_limit",
                triggered=triggered,
                action="pause" if triggered else "",
                detail=f"daily_loss={reading.daily_loss_pct:.1%}" if triggered else "",
            )
        )

        # Rule 2: Win rate below 50% (from settlements, need enough data)
        enough_settlements = reading.total_settlements >= 10
        low_accuracy = enough_settlements and reading.win_rate < 0.50
        rules.append(
            RuleResult(
                rule_name="low_accuracy",
                triggered=low_accuracy,
                action="increase_min_edge" if low_accuracy else "",
                detail=f"win_rate={reading.win_rate:.1%} ({reading.total_settlements} settlements)"
                if low_accuracy
                else "",
                adjustment_key="min_edge_cents" if low_accuracy else "",
                adjustment_value=self._compute_new_min_edge(reading, direction="up")
                if low_accuracy
                else None,
            )
        )

        # Rule 3: Consecutive losses > 8
        triggered = reading.consecutive_losses > 8
        rules.append(
            RuleResult(
                rule_name="consecutive_losses",
                triggered=triggered,
                action="increase_min_edge" if triggered else "",
                detail=f"consecutive_losses={reading.consecutive_losses}" if triggered else "",
                adjustment_key="min_edge_cents" if triggered else "",
                adjustment_value=self._compute_new_min_edge(reading, direction="up")
                if triggered
                else None,
            )
        )

        # Rule 4: Calibration drift (simple proxy: mean |error| > 0.15)
        if reading.settlement_errors:
            mean_error = sum(abs(e) for e in reading.settlement_errors) / len(
                reading.settlement_errors
            )
            triggered = mean_error > 0.15
        else:
            mean_error = 0.0
            triggered = False
        rules.append(
            RuleResult(
                rule_name="calibration_drift",
                triggered=triggered,
                action="scale_kelly" if triggered else "",
                detail=f"mean_abs_error={mean_error:.3f}" if triggered else "",
                adjustment_key="kelly_fraction_cap" if triggered else "",
                adjustment_value=self._compute_new_kelly(direction="down") if triggered else None,
            )
        )

        # Rule 5: Kill switch active → alert only
        rules.append(
            RuleResult(
                rule_name="kill_switch_active",
                triggered=reading.kill_switch_active,
                action="alert" if reading.kill_switch_active else "",
                detail="kill switch tripped" if reading.kill_switch_active else "",
            )
        )

        # Rule 6: Hysteresis — decrease min_edge when conditions improve.
        # Only fires when win_rate > 55% with enough data AND current
        # min_edge is above the configured floor.
        current_min_edge: int = self._adjuster.load().get(
            "min_edge_cents", self._config.min_edge_floor
        )
        improving = (
            reading.total_settlements >= 10
            and reading.win_rate > 0.55
            and current_min_edge > self._config.min_edge_floor
        )
        rules.append(
            RuleResult(
                rule_name="hysteresis_recovery",
                triggered=improving,
                action="decrease_min_edge" if improving else "",
                detail=(
                    f"win_rate={reading.win_rate:.1%}, "
                    f"min_edge={current_min_edge}"
                    f"→{self._compute_new_min_edge(reading, direction='down')}"
                )
                if improving
                else "",
                adjustment_key="min_edge_cents" if improving else "",
                adjustment_value=self._compute_new_min_edge(reading, direction="down")
                if improving
                else None,
            )
        )

        return rules

    def get_status(self) -> dict[str, Any]:
        """Get current monitor status (overrides + last cycle info)."""
        state = self._adjuster.load_full()
        last_cycle = self._get_last_cycle()
        return {
            "overrides": state.get("overrides", {}),
            "reasons": state.get("reasons", {}),
            "updated_at": state.get("updated_at"),
            "cycle_count": state.get("cycle_count", 0),
            "last_cycle": last_cycle,
        }

    def reset(self) -> None:
        """Clear all overrides."""
        self._adjuster.clear()
        logger.info("Monitor overrides cleared")

    def get_history(self, last_n: int = 10) -> list[dict[str, Any]]:
        """Get recent experiment log entries."""
        if not self._experiment_log.exists():
            return []
        lines = self._experiment_log.read_text().strip().splitlines()
        entries = []
        for line in lines[-last_n:]:
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return entries

    # ------------------------------------------------------------------
    # Internal methods
    # ------------------------------------------------------------------

    def _collect_from_logs(self, reading: MonitorReading) -> None:
        """Query JSONL trade logs via LogQueryEngine."""
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(self._log_dir)

        # Total signals (last 24 hours)
        try:
            df = engine.query("SELECT COUNT(*) as cnt FROM logs WHERE event = 'signal'")
            if not df.empty:
                reading.total_signals = int(df.iloc[0]["cnt"])
        except Exception:
            logger.debug("paper_monitor: log query failed", exc_info=True)

        # Approved signals
        try:
            df = engine.query(
                "SELECT COUNT(*) as cnt FROM logs "
                "WHERE event = 'signal' "
                "AND CAST(json_extract(data, '$.risk_approved') AS BOOLEAN) = true"
            )
            if not df.empty:
                reading.approved_signals = int(df.iloc[0]["cnt"])
        except Exception:
            logger.debug("paper_monitor: log query failed", exc_info=True)

        # Fills
        try:
            df = engine.fills()
            if not df.empty:
                reading.total_fills = len(df)
        except Exception:
            logger.debug("paper_monitor: log query failed", exc_info=True)

        # Settlements: wins/losses
        try:
            df = engine.query(
                "SELECT "
                "  COUNT(*) as total, "
                "  SUM(CASE WHEN CAST(json_extract(data, '$.pnl_cents') AS INTEGER) > 0 "
                "       THEN 1 ELSE 0 END) as wins "
                "FROM logs WHERE event = 'settlement'"
            )
            if not df.empty and df.iloc[0]["total"] > 0:
                reading.total_settlements = int(df.iloc[0]["total"])
                reading.wins = int(df.iloc[0]["wins"])
                reading.losses = reading.total_settlements - reading.wins
                reading.win_rate = reading.wins / reading.total_settlements
        except Exception:
            logger.debug("paper_monitor: log query failed", exc_info=True)

        # Settlement calibration errors (|predicted - actual|)
        try:
            df = engine.query(
                "SELECT "
                "  CAST(json_extract(data, '$.model_prob') AS DOUBLE) as pred, "
                "  CAST(json_extract(data, '$.outcome') AS INTEGER) as outcome "
                "FROM logs WHERE event = 'settlement' "
                "AND json_extract(data, '$.model_prob') IS NOT NULL"
            )
            if not df.empty:
                reading.settlement_errors = [
                    float(row["pred"]) - float(row["outcome"])
                    for _, row in df.iterrows()
                    if row["pred"] is not None and row["outcome"] is not None
                ]
        except Exception:
            logger.debug("paper_monitor: log query failed", exc_info=True)

        # Daily P&L
        try:
            today = datetime.now(UTC).strftime("%Y-%m-%d")
            df = engine.query(
                f"SELECT COALESCE(SUM(CAST(json_extract(data, '$.pnl_cents') AS INTEGER)), 0) "
                f"as daily_pnl FROM logs "
                f"WHERE event = 'settlement' AND timestamp >= '{today}'"
            )
            if not df.empty:
                reading.daily_pnl_cents = int(df.iloc[0]["daily_pnl"])
        except Exception:
            logger.debug("paper_monitor: log query failed", exc_info=True)

        # Consecutive losses (from settlement events, most recent first)
        try:
            df = engine.query(
                "SELECT CAST(json_extract(data, '$.pnl_cents') AS INTEGER) as pnl "
                "FROM logs WHERE event = 'settlement' "
                "ORDER BY timestamp DESC LIMIT 20"
            )
            if not df.empty:
                streak = 0
                for _, row in df.iterrows():
                    if row["pnl"] is not None and int(row["pnl"]) <= 0:
                        streak += 1
                    else:
                        break
                reading.consecutive_losses = streak
        except Exception:
            logger.debug("paper_monitor: log query failed", exc_info=True)

    def _collect_from_checkpoint(self, reading: MonitorReading) -> None:
        """Read PnL checkpoint JSON.

        The PnLTracker checkpoint stores cash_cents, realized_pnl_cents,
        and unrealized_pnl_cents — but NOT equity_cents or peak_equity_cents
        as top-level keys.  We derive equity from available fields.
        """
        if not self._checkpoint_path.exists():
            return

        try:
            data = json.loads(self._checkpoint_path.read_text())
        except (json.JSONDecodeError, OSError):
            return

        # Derive equity from checkpoint fields that PnLTracker actually writes
        initial = data.get("initial_equity_cents", 0)
        realized = data.get("realized_pnl_cents", 0)
        unrealized = data.get("unrealized_pnl_cents", 0)
        reading.equity_cents = initial + realized + unrealized
        # Peak equity is not tracked in checkpoint; use current as floor
        reading.peak_equity_cents = max(reading.equity_cents, initial)
        reading.open_positions = len(data.get("positions", {}))

        # Kill switch state
        kill_switch = data.get("kill_switch", {})
        reading.kill_switch_active = kill_switch.get("active", False)

    def _compute_new_min_edge(
        self,
        reading: MonitorReading,
        *,
        direction: str,
    ) -> int:
        """Compute new min_edge_cents value with bounds."""
        current: int = self._adjuster.load().get("min_edge_cents", 8)
        if direction == "up":
            new_value = current + 2
        else:
            new_value = current - 1
        return max(
            self._config.min_edge_floor,
            min(self._config.min_edge_ceiling, new_value),
        )

    def _compute_new_kelly(self, *, direction: str) -> float:
        """Compute new kelly_fraction_cap value with bounds."""
        current: float = self._adjuster.load().get("kelly_fraction_cap", 0.15)
        if direction == "down":
            new_value = current * 0.5  # Halve it
        else:
            new_value = min(current * 1.5, 0.25)
        return max(
            self._config.kelly_cap_floor,
            min(self._config.kelly_cap_ceiling, round(new_value, 3)),
        )

    def _execute(self, rules: list[RuleResult]) -> list[str]:
        """Execute triggered rules by writing config overrides."""
        actions: list[str] = []

        for rule in rules:
            if not rule.triggered:
                continue

            if rule.action == "alert":
                logger.warning("ALERT: %s — %s", rule.rule_name, rule.detail)
                actions.append(f"alert:{rule.rule_name}")
                continue

            if rule.action == "pause":
                logger.warning("PAUSE: %s — %s", rule.rule_name, rule.detail)
                actions.append(f"pause:{rule.rule_name}")
                continue

            if rule.adjustment_key and rule.adjustment_value is not None:
                # Determine bounds
                bounds: tuple[int | float, int | float] | None
                if rule.adjustment_key == "min_edge_cents":
                    bounds = (self._config.min_edge_floor, self._config.min_edge_ceiling)
                elif rule.adjustment_key == "kelly_fraction_cap":
                    bounds = (self._config.kelly_cap_floor, self._config.kelly_cap_ceiling)
                else:
                    bounds = None

                changed = self._adjuster.set(
                    rule.adjustment_key,
                    rule.adjustment_value,
                    reason=f"{rule.rule_name}: {rule.detail}",
                    bounds=bounds,
                )
                if changed:
                    actions.append(f"adjust:{rule.adjustment_key}={rule.adjustment_value}")

        return actions

    def _log_cycle(self, result: CycleResult) -> None:
        """Append cycle result to experiment JSONL log."""
        self._experiment_log.parent.mkdir(parents=True, exist_ok=True)
        with open(self._experiment_log, "a") as f:
            f.write(json.dumps(result.to_dict(), default=str) + "\n")

    def _get_last_cycle(self) -> dict[str, Any] | None:
        """Get the most recent experiment log entry."""
        if not self._experiment_log.exists():
            return None
        lines = self._experiment_log.read_text().strip().splitlines()
        if not lines:
            return None
        try:
            result: dict[str, Any] = json.loads(lines[-1])
            return result
        except json.JSONDecodeError:
            return None
