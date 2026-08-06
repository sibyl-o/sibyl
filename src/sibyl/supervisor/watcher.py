"""Supervisor watcher — scans paper state and queues refits.

Runs every 5 minutes via systemd timer.  Purely deterministic — no LLM.

Data sources:
  - data/paper_*_state.json — equity, positions, kill switches
  - data/settlements.jsonl — settlement outcomes (if present)
  - data/refit_triggers/*.json — persisted refit trigger state (if present)

Logic per cycle:
  1. Load all paper state files → per-domain metrics
  2. Load or replay settlements into BayesianRefitTrigger per domain
  3. For each domain where should_refit() AND cooldown expired → add PendingRefit
  4. Emergency: drawdown > threshold → ConfigAdjuster pause override
  5. Write updated state, append to supervisor_log.jsonl
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sibyl.supervisor.config import SupervisorConfig
from sibyl.supervisor.intervention_tracker import InterventionTracker
from sibyl.supervisor.state import Intervention, PendingRefit, SupervisorState, locked_state

logger = logging.getLogger(__name__)

# Map paper state filenames to domains
_PAPER_STATE_PATTERNS = {
    "paper_economics_state.json": "economics",
    "paper_mm_economics_state.json": "economics",
    "paper_crypto_state.json": "crypto",
    "paper_nfl_state.json": "nfl",
    "paper_nhl_state.json": "nhl",
    "paper_mlb_state.json": "mlb",
    # paper_weather_fx_state.json + paper_equities_state.json retired 2026-06-04
    # (orphan zombie books — see ops_dashboard._PAPER_STATE_REGISTRY note).
    "paper_weather_state.json": "weather",
    "paper_vrp_state.json": "crypto",
}


def _parse_domain_from_filename(filename: str) -> str | None:
    """Extract domain from paper state filename."""
    return _PAPER_STATE_PATTERNS.get(filename)


def _load_paper_states(data_dir: Path) -> dict[str, dict[str, Any]]:
    """Load all paper_*_state.json files → {domain: metrics}."""
    domain_metrics: dict[str, dict[str, Any]] = {}

    for path in sorted(data_dir.glob("paper_*_state.json")):
        domain = _parse_domain_from_filename(path.name)
        if domain is None:
            logger.debug("Skipping unrecognized paper state: %s", path.name)
            continue
        try:
            data = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            logger.warning("Failed to read %s", path)
            continue

        initial = data.get("initial_equity_cents", 100_000)
        cash = data.get("cash_cents", initial)
        unrealized = data.get("unrealized_pnl_cents", 0)
        equity = cash + unrealized
        trade_count = data.get("trade_count", 0)
        winning = data.get("winning_trades", 0)
        positions = data.get("positions", {})
        kill_switch = data.get("kill_switch_active", False)

        drawdown_pct = 0.0
        if initial > 0:
            drawdown_pct = max(0.0, (initial - equity) / initial)

        win_rate = winning / trade_count if trade_count > 0 else 0.0

        # Aggregate per domain (take worst drawdown, sum trades)
        if domain in domain_metrics:
            existing = domain_metrics[domain]
            existing["equity_cents"] += equity - initial  # net P&L additive
            existing["drawdown_pct"] = max(existing["drawdown_pct"], drawdown_pct)
            existing["trade_count"] += trade_count
            existing["winning_trades"] += winning
            existing["n_positions"] += len(positions)
            existing["kill_switch"] = existing["kill_switch"] or kill_switch
        else:
            domain_metrics[domain] = {
                "equity_cents": equity,
                "initial_equity_cents": initial,
                "drawdown_pct": drawdown_pct,
                "trade_count": trade_count,
                "winning_trades": winning,
                "win_rate": win_rate,
                "n_positions": len(positions),
                "kill_switch": kill_switch,
                "state_file": str(path),
            }

    return domain_metrics


def _load_or_create_trigger(
    domain: str,
    triggers_dir: Path,
    config: SupervisorConfig,
) -> Any:
    """Load persisted BayesianRefitTrigger or create a fresh one."""
    from sibyl.learning.refit_trigger import BayesianRefitTrigger

    trigger_path = triggers_dir / f"{domain}.json"
    if trigger_path.exists():
        try:
            return BayesianRefitTrigger.load(trigger_path)
        except (json.JSONDecodeError, KeyError, OSError):
            logger.warning("Failed to load trigger for %s, creating fresh", domain)

    return BayesianRefitTrigger(
        domain=domain,
        model_name=f"{domain}_production",
        accuracy_threshold=config.default_accuracy_threshold,
        min_observations=config.default_min_observations,
    )


def _replay_settlements(
    triggers: dict[str, Any],
    settlements_path: Path,
    start_offset: int = 0,
) -> int:
    """Replay settlement events into refit triggers.

    Args:
        triggers: domain -> BayesianRefitTrigger mapping.
        settlements_path: Path to settlements.jsonl file.
        start_offset: Line offset to start from (high-water mark).

    Returns:
        The new high-water mark (total lines processed).
    """
    from sibyl.learning.settlement_bus import SettlementEvent

    if not settlements_path.exists():
        return start_offset

    try:
        lines = settlements_path.read_text().strip().splitlines()
    except OSError:
        logger.warning("Failed to read settlements from %s", settlements_path)
        return start_offset

    # Only replay lines after the high-water mark
    new_lines = lines[start_offset:]
    replayed = 0

    for line in new_lines:
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue

        domain = data.get("domain", "")
        trigger = triggers.get(domain)
        if trigger is None:
            continue

        # Coerce numerics with `or default` guard — dict.get("k", default) only
        # returns the default if the key is missing. A key with an explicit
        # null value (e.g. `{"predicted_prob": null}`, common when upstream
        # producers don't set the field) returns None, and `float(None)`
        # raises TypeError. Crashed the supervisor service on 2026-05-13.
        predicted_prob = data.get("predicted_prob")
        realized_pnl_cents = data.get("realized_pnl_cents")
        settled_at = data.get("settled_at") or data.get("timestamp")
        # WS-3: the settlements.jsonl record has carried "quantity" since the
        # ADR-021 provenance write; thread it through (same None-vs-missing
        # guard as the numerics above — an explicit null must not int()-crash).
        quantity_raw = data.get("quantity")
        quantity = (
            quantity_raw
            if isinstance(quantity_raw, int)
            and not isinstance(quantity_raw, bool)
            and quantity_raw > 0
            else None
        )
        event = SettlementEvent(
            contract_id=data.get("contract_id", ""),
            predicted_prob=float(predicted_prob) if predicted_prob is not None else 0.5,
            # LiveTrader writes "outcome_yes", test fixtures use "outcome"
            outcome=bool(data.get("outcome_yes", data.get("outcome", False))),
            realized_pnl_cents=int(realized_pnl_cents) if realized_pnl_cents is not None else 0,
            side=data.get("side", "yes"),
            domain=domain,
            settled_at=datetime.fromisoformat(settled_at) if settled_at else datetime.now(UTC),
            quantity=quantity,
        )
        trigger.on_settlement(event)
        replayed += 1

    if replayed > 0:
        logger.info(
            "Replayed %d new settlements (offset %d -> %d)",
            replayed,
            start_offset,
            len(lines),
        )

    return len(lines)


class SupervisorWatcher:
    """Scans paper trading state, detects problems, queues refits."""

    def __init__(
        self,
        config: SupervisorConfig | None = None,
        data_dir: str | Path = "data",
        festina_probe: Any | None = None,
    ) -> None:
        self._config = config or SupervisorConfig()
        self._data_dir = Path(data_dir)
        self._triggers_dir = self._data_dir / "refit_triggers"
        self._intervention_tracker = InterventionTracker()
        self._last_replayed_offset: int = self._load_replay_offset()
        # festina_probe is duck-typed (any object with .check() -> report).
        # Default None means "skip" — matches WatcherRunner's contract so
        # tests and non-Festina supervisor deployments don't have to mock
        # the DB-dependent probe. ADR-002 discipline pattern #1 surfaces
        # via the `festina` keys in the run_cycle() summary when injected.
        self._festina_probe = festina_probe

    def run_cycle(self) -> dict[str, Any]:
        """Execute one watcher scan cycle.

        Returns a summary dict for logging / CLI display.
        """
        domain_metrics = _load_paper_states(self._data_dir)

        # Build refit triggers (load persisted or create fresh)
        triggers: dict[str, Any] = {}
        for domain in domain_metrics:
            triggers[domain] = _load_or_create_trigger(
                domain,
                self._triggers_dir,
                self._config,
            )

        # Replay settlements into triggers (only new lines since last cycle)
        # LiveTrader writes to logs/trading/settlements.jsonl;
        # also check data/settlements.jsonl for backwards compat
        for settlements_path in [
            self._data_dir.parent / "logs" / "trading" / "settlements.jsonl",
            self._data_dir / "settlements.jsonl",
        ]:
            if settlements_path.exists():
                self._last_replayed_offset = _replay_settlements(
                    triggers,
                    settlements_path,
                    self._last_replayed_offset,
                )
                self._save_replay_offset(self._last_replayed_offset)
                break  # Use first found

        # Check each domain under the state lock
        new_refits: list[str] = []
        emergencies: list[str] = []

        with locked_state(self._config.state_path) as state:
            for domain, metrics in domain_metrics.items():
                # Emergency drawdown check
                if metrics["drawdown_pct"] > self._config.emergency_drawdown_pct:
                    self._handle_emergency(domain, metrics, state)
                    emergencies.append(domain)
                    continue

                # Check refit trigger
                trigger = triggers.get(domain)
                if trigger is None:
                    continue

                rec = trigger.get_recommendation()
                if rec is None:
                    continue

                # Check cooldown
                if state.is_cooldown_active(domain):
                    logger.info(
                        "Refit recommended for %s but cooldown active",
                        domain,
                    )
                    continue

                refit = PendingRefit(
                    domain=domain,
                    reason=rec.reason,
                    confidence=rec.confidence,
                    accuracy_posterior=rec.accuracy_posterior,
                    n_observations=rec.n_observations,
                    queued_at=datetime.now(UTC).isoformat(),
                )
                state.add_pending_refit(refit)
                new_refits.append(domain)
                logger.info(
                    "Queued refit for %s: %s (confidence=%.2f)",
                    domain,
                    rec.reason,
                    rec.confidence,
                )

            # Update intervention outcomes
            self._intervention_tracker.evaluate_pending(
                state,
                domain_metrics,
            )

            # Update timestamp (save happens automatically on context exit)
            state.last_watch_cycle = datetime.now(UTC).isoformat()

        # Persist triggers (outside state lock — independent files)
        self._triggers_dir.mkdir(parents=True, exist_ok=True)
        for domain, trigger in triggers.items():
            trigger.save(self._triggers_dir / f"{domain}.json")

        festina_report = self._probe_festina_staleness()

        # Append to log
        summary = {
            "timestamp": datetime.now(UTC).isoformat(),
            "event": "watch_cycle",
            "domains_scanned": list(domain_metrics.keys()),
            "new_refits": new_refits,
            "emergencies": emergencies,
            "pending_refits": len(state.pending_refits),
            "domain_metrics": {
                d: {
                    "equity_cents": m["equity_cents"],
                    "drawdown_pct": round(m["drawdown_pct"], 4),
                    "trade_count": m["trade_count"],
                    "win_rate": round(m.get("win_rate", 0), 4),
                }
                for d, m in domain_metrics.items()
            },
            "festina": festina_report,
        }
        self._append_log(summary)

        return summary

    def _probe_festina_staleness(self) -> dict[str, Any]:
        """Call the injected FestinaStalenessCheck and return a summary dict.

        Returns an empty-enabled=False dict when no probe is injected, so
        downstream log readers can distinguish "Festina monitoring is off"
        from "Festina is fresh" without scanning for missing keys.
        """
        if self._festina_probe is None:
            return {"enabled": False}
        try:
            report = self._festina_probe.check()
        except Exception as exc:  # noqa: BLE001 — probe must not poison watcher
            logger.warning("Festina staleness probe raised: %s", exc)
            return {
                "enabled": True,
                "is_stale": False,
                "probe_error": True,
                "message": f"probe raised: {exc}",
            }
        # probe_error takes precedence (staleness unknown under DB error);
        # matches the mutual-exclusion semantic from the WatcherRunner wire.
        if report.probe_error:
            logger.warning("Festina probe error: %s", report.message)
            return {
                "enabled": True,
                "is_stale": False,
                "probe_error": True,
                "message": report.message,
            }
        if report.is_stale:
            logger.warning("Festina weekly cadence stale: %s", report.message)
        return {
            "enabled": True,
            "is_stale": report.is_stale,
            "probe_error": False,
            "message": report.message,
        }

    def _emergency_recently_recorded(
        self,
        domain: str,
        state: SupervisorState,
        trigger: str = "emergency_drawdown",
    ) -> bool:
        """True iff the most recent matching intervention is still inside the dedup window.

        Walks interventions newest → oldest until it finds one for ``domain`` +
        ``trigger``. If that match is within ``emergency_intervention_cooldown_hours``,
        the caller should suppress recording. Without this check, a sustained
        drawdown emits an identical intervention every 5-min watch cycle, which
        floods supervisor_log.jsonl and the audit trail.
        """
        cutoff = datetime.now(UTC) - timedelta(
            hours=self._config.emergency_intervention_cooldown_hours
        )
        for prev in reversed(state.interventions):
            if prev.domain != domain or prev.trigger != trigger:
                continue
            try:
                prev_time = datetime.fromisoformat(prev.timestamp)
            except ValueError:
                return False
            return prev_time > cutoff
        return False

    def _handle_emergency(
        self,
        domain: str,
        metrics: dict[str, Any],
        state: SupervisorState,
    ) -> None:
        """Handle emergency drawdown — pause trading via ConfigAdjuster."""
        from sibyl.monitoring.config_adjuster import ConfigAdjuster

        if self._emergency_recently_recorded(domain, state):
            logger.debug(
                "Suppressing duplicate emergency for %s (within %.1fh cooldown)",
                domain,
                self._config.emergency_intervention_cooldown_hours,
            )
            return

        logger.warning(
            "EMERGENCY: %s drawdown %.1f%% > %.1f%% threshold",
            domain,
            metrics["drawdown_pct"] * 100,
            self._config.emergency_drawdown_pct * 100,
        )

        if not self._config.dry_run:
            adjuster = ConfigAdjuster()
            adjuster.set(
                "kill_switch_active",
                True,
                reason=f"supervisor emergency: {domain} drawdown {metrics['drawdown_pct']:.1%}",
            )

        intervention = Intervention(
            timestamp=datetime.now(UTC).isoformat(),
            domain=domain,
            trigger="emergency_drawdown",
            action="pause" if not self._config.dry_run else "pause_dry_run",
            details={
                "drawdown_pct": metrics["drawdown_pct"],
                "threshold": self._config.emergency_drawdown_pct,
            },
            pre_metrics={
                "equity_cents": metrics["equity_cents"],
                "drawdown_pct": metrics["drawdown_pct"],
            },
        )
        state.record_intervention(intervention)

    @property
    def _replay_offset_path(self) -> Path:
        """Path to the file that persists the settlement replay high-water mark."""
        return self._triggers_dir / "_replay_offset.json"

    def _load_replay_offset(self) -> int:
        """Load the persisted settlement replay high-water mark."""
        if self._replay_offset_path.exists():
            try:
                data = json.loads(self._replay_offset_path.read_text())
                return int(data.get("offset", 0))
            except (json.JSONDecodeError, OSError, ValueError):
                logger.warning("Failed to load replay offset, starting from 0")
        return 0

    def _save_replay_offset(self, offset: int) -> None:
        """Persist the settlement replay high-water mark."""
        self._triggers_dir.mkdir(parents=True, exist_ok=True)
        self._replay_offset_path.write_text(
            json.dumps({"offset": offset, "updated_at": datetime.now(UTC).isoformat()})
        )

    def _append_log(self, entry: dict[str, Any]) -> None:
        """Append entry to supervisor JSONL log."""
        log_path = Path(self._config.log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a") as f:
            f.write(json.dumps(entry, default=str) + "\n")
