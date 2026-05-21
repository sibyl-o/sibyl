"""Architect daemon — async event loop with adaptive tick intervals.

Supports two modes:
  - ``--once``: single tick, print advice, exit (saves LLM budget)
  - continuous: long-running daemon with systemd watchdog integration

Follows the LiveTrader.run() pattern for signal handling and watchdog.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import signal as _signal
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.architect.config import ArchitectConfig
from sibyl.architect.heartbeat import write_heartbeat
from sibyl.architect.knowledge_graph import KnowledgeGraph
from sibyl.architect.state_collector import StateCollector

logger = logging.getLogger(__name__)


class ArchitectDaemon:
    """Autonomous supervisory daemon wrapping the existing supervisor.

    Orchestrates: state collection → knowledge graph → cross-domain analysis
    → LLM reasoning (conditional) → actions → feedback evaluation.
    """

    def __init__(
        self,
        config: ArchitectConfig | None = None,
        *,
        once: bool = False,
        dry_run: bool | None = None,
    ) -> None:
        self._config = config or ArchitectConfig()
        self._once = once
        if dry_run is not None:
            self._config.dry_run = dry_run

        self._state_collector = StateCollector(data_dir=self._config.data_dir)
        self._knowledge_graph = KnowledgeGraph(db_path=self._config.db_path)

        # Lazy-loaded components (set via wire_* methods or on first tick)
        self._watcher: Any = None
        self._cross_domain: Any = None
        self._decision_engine: Any = None
        self._reasoning: Any = None
        self._feedback: Any = None
        self._actions: Any = None

        # State
        self._running = False
        self._tick_count = 0
        self._last_tick_ts: str = ""

        # systemd notify support (optional). Prefer sdnotify (pure Python,
        # ships in core deps) over the C-extension systemd.daemon. Without
        # this, Type=notify units silently never sent READY=1 and systemd
        # timed them out — see live_trader.py for the full incident note.
        self._sd_notify: Any = None
        try:
            import sdnotify

            self._sd_notify = sdnotify.SystemdNotifier().notify
        except ImportError:
            try:
                from systemd.daemon import notify  # type: ignore[import-not-found]

                self._sd_notify = notify
            except ImportError:
                pass

    # -- Component wiring ----------------------------------------------------

    def wire_watcher(self, watcher: Any) -> None:
        """Inject a SupervisorWatcher (wraps, doesn't replace)."""
        self._watcher = watcher

    def wire_cross_domain(self, correlator: Any) -> None:
        """Inject a CrossDomainCorrelator."""
        self._cross_domain = correlator

    def wire_decision_engine(self, engine: Any) -> None:
        """Inject a DecisionEngine."""
        self._decision_engine = engine

    def wire_reasoning(self, reasoning: Any) -> None:
        """Inject a ReasoningEngine."""
        self._reasoning = reasoning

    def wire_feedback(self, feedback: Any) -> None:
        """Inject a FeedbackLoop."""
        self._feedback = feedback

    def wire_actions(self, actions: Any) -> None:
        """Inject an ActionCatalog."""
        self._actions = actions

    # -- Lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        """Initialize the daemon."""
        self._running = True
        if not self._once:
            self._setup_signal_handlers()
        if self._sd_notify:
            self._sd_notify("READY=1")
        logger.info(
            "Architect daemon started (once=%s, dry_run=%s)",
            self._once,
            self._config.dry_run,
        )

    async def stop(self) -> None:
        """Graceful shutdown."""
        self._running = False
        self._knowledge_graph.close()
        if self._sd_notify:
            self._sd_notify("STOPPING=1")
        logger.info("Architect daemon stopped after %d ticks", self._tick_count)

    async def run(self) -> None:
        """Main event loop — run ticks until stopped or once complete."""
        if self._once:
            result = await self.tick()
            self._print_tick_result(result)
            return

        while self._running:
            result = await self.tick()
            interval = self._compute_interval(result)

            # Watchdog ping
            if self._sd_notify:
                self._sd_notify("WATCHDOG=1")

            # Adaptive sleep
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break

    async def tick(self) -> dict[str, Any]:
        """Execute one supervisor tick.

        Returns a summary dict describing what happened.
        """
        self._tick_count += 1
        self._last_tick_ts = datetime.now(UTC).isoformat()
        result: dict[str, Any] = {
            "tick": self._tick_count,
            "timestamp": self._last_tick_ts,
            "actions": [],
            "watcher_summary": {},
            "cross_domain": {},
            "reasoning_used": False,
            "interval_s": self._config.tick_interval_base_s,
        }

        # 1. Collect unified state
        snapshot = self._state_collector.collect()
        rows = self._knowledge_graph.ingest_snapshot(snapshot)
        result["domains_scanned"] = list(snapshot.domains.keys())
        result["rows_ingested"] = rows
        result["snapshot"] = snapshot

        # 2. Deterministic checks (wraps existing watcher)
        if self._watcher is not None:
            try:
                watcher_result = self._watcher.run_cycle()
                result["watcher_summary"] = watcher_result
            except Exception:
                logger.warning("Watcher cycle failed", exc_info=True)
                result["watcher_summary"] = {"error": "watcher_failed"}

        # 3. Cross-domain analysis
        if self._cross_domain is not None:
            try:
                cross_report = self._cross_domain.analyze(
                    snapshot,
                    self._knowledge_graph,
                )
                result["cross_domain"] = cross_report
            except Exception:
                logger.warning("Cross-domain analysis failed", exc_info=True)

        # 4. LLM reasoning (conditional, budget-gated)
        actions: list[dict[str, Any]] = []
        if self._decision_engine is not None:
            needs = self._decision_engine.needs_reasoning(
                snapshot,
                result.get("cross_domain", {}),
                result.get("watcher_summary", {}),
            )
            if needs and self._reasoning is not None:
                try:
                    reasoning_result = self._reasoning.reason(
                        snapshot,
                        result.get("cross_domain", {}),
                        self._knowledge_graph,
                    )
                    actions.extend(reasoning_result.get("actions", []))
                    result["reasoning_used"] = True
                    result["reasoning_summary"] = reasoning_result.get("summary", "")
                except Exception:
                    logger.warning("LLM reasoning failed", exc_info=True)

        # 5. Execute actions (guardrail-checked)
        if actions and self._actions is not None:
            for action in actions:
                if not self._config.dry_run:
                    try:
                        executed = self._actions.execute(action)
                        if executed:
                            result["actions"].append(action)
                            self._knowledge_graph.log_decision(
                                category=action.get("type", "unknown"),
                                domain=action.get("domain"),
                                reasoning=action.get("reasoning", ""),
                                action_taken=action.get("action", ""),
                                confidence=action.get("confidence", 0.0),
                            )
                    except Exception:
                        logger.warning(
                            "Action execution failed: %s",
                            action,
                            exc_info=True,
                        )
                else:
                    result["actions"].append({**action, "dry_run": True})

        # 6. Feedback evaluation
        if self._feedback is not None:
            try:
                self._feedback.evaluate_pending(self._knowledge_graph)
            except Exception:
                logger.warning("Feedback evaluation failed", exc_info=True)

        # 7. Heartbeat — claims the orchestrator role for this data dir
        # so the legacy supervisor-watch timer no-ops while we're alive.
        write_heartbeat(
            self._config.data_dir,
            tick=self._tick_count,
            interval_s=result["interval_s"],
        )

        # 8. Append to log
        self._append_log(result)

        return result

    # -- Adaptive interval ---------------------------------------------------

    def _compute_interval(self, tick_result: dict[str, Any]) -> float:
        """Choose next tick interval based on system state."""
        # Crisis: any kill switch or high drawdown
        watcher = tick_result.get("watcher_summary", {})
        if watcher.get("emergencies"):
            return self._config.tick_interval_crisis_s

        # Calm: no positions anywhere
        domains = tick_result.get("domains_scanned", [])
        if not domains:
            return self._config.tick_interval_calm_s

        # Night check: US markets closed (simplified — between 1-13 UTC)
        hour = datetime.now(UTC).hour
        if 1 <= hour <= 13:
            # Only crypto trades 24/7, so check if we have non-crypto positions
            cross = tick_result.get("cross_domain", {})
            has_non_crypto = any(d != "crypto" for d in cross.get("active_domains", domains))
            if has_non_crypto:
                return self._config.tick_interval_night_s

        return self._config.tick_interval_base_s

    # -- Signal handling -----------------------------------------------------

    def _setup_signal_handlers(self) -> None:
        """Register SIGTERM for graceful shutdown, SIGUSR1 for status dump."""
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(
            _signal.SIGTERM,
            functools.partial(self._handle_sigterm),
        )
        loop.add_signal_handler(
            _signal.SIGUSR1,
            functools.partial(self._handle_sigusr1),
        )

    def _handle_sigterm(self) -> None:
        """SIGTERM → graceful shutdown."""
        logger.info("SIGTERM received — stopping Architect daemon")
        self._running = False

    def _handle_sigusr1(self) -> None:
        """SIGUSR1 → dump current status to log."""
        logger.info(
            "Architect status: ticks=%d last=%s",
            self._tick_count,
            self._last_tick_ts,
        )

    # -- Logging -------------------------------------------------------------

    def _append_log(self, entry: dict[str, Any]) -> None:
        """Append tick result to JSONL log."""
        log_path = Path(self._config.log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a") as f:
            f.write(json.dumps(entry, default=str) + "\n")

    def _print_tick_result(self, result: dict[str, Any]) -> None:
        """Pretty-print tick result for --once mode."""
        try:
            from rich.console import Console
            from rich.table import Table

            console = Console()

            console.print(f"\n[bold]Architect Tick #{result['tick']}[/]")
            console.print(f"Timestamp: {result['timestamp']}")
            console.print(f"Domains scanned: {', '.join(result.get('domains_scanned', []))}")

            # Watcher summary
            ws = result.get("watcher_summary", {})
            if ws and not ws.get("error"):
                new_refits = ws.get("new_refits", [])
                emergencies = ws.get("emergencies", [])
                if new_refits:
                    console.print(f"[yellow]New refits queued: {new_refits}[/]")
                if emergencies:
                    console.print(f"[red]Emergencies: {emergencies}[/]")

            # Domain metrics table (from snapshot — richer than watcher dict)
            snapshot = result.get("snapshot")
            if snapshot and snapshot.domains:
                table = Table(title="Domain Metrics")
                table.add_column("Domain")
                table.add_column("Equity", justify="right")
                table.add_column("Drawdown", justify="right")
                table.add_column("Trades", justify="right")
                table.add_column("Win Rate", justify="right")
                table.add_column("Unreal P&L", justify="right")
                table.add_column("Positions", justify="right")
                for name, ds in sorted(snapshot.domains.items()):
                    # Show N/A for win rate when all trades are unsettled
                    if ds.trade_count > 0 and ds.winning_trades == 0 and ds.n_positions > 0:
                        wr_str = "[dim]N/A[/]"
                    else:
                        wr_str = f"{ds.win_rate:.1%}"
                    # Color unrealized P&L
                    upnl = ds.unrealized_pnl_cents
                    if upnl > 0:
                        upnl_str = f"[green]+${upnl / 100:.0f}[/]"
                    elif upnl < 0:
                        upnl_str = f"[red]-${abs(upnl) / 100:.0f}[/]"
                    else:
                        upnl_str = "$0"
                    table.add_row(
                        name,
                        f"${ds.equity_cents / 100:.0f}",
                        f"{ds.drawdown_pct:.1%}",
                        str(ds.trade_count),
                        wr_str,
                        upnl_str,
                        str(ds.n_positions),
                    )
                console.print(table)

            # Cross-domain
            cross = result.get("cross_domain", {})
            if cross:
                console.print(f"\n[bold]Cross-Domain:[/] {json.dumps(cross, indent=2)}")

            # Actions
            actions = result.get("actions", [])
            if actions:
                console.print(f"\n[bold]Actions taken:[/] {len(actions)}")
                for a in actions:
                    dry = " [dim](dry run)[/]" if a.get("dry_run") else ""
                    console.print(f"  • {a.get('action', '?')} → {a.get('domain', '?')}{dry}")
            else:
                console.print("\n[dim]No actions taken this tick.[/]")

            if result.get("reasoning_used"):
                console.print(f"\n[bold]LLM reasoning:[/] {result.get('reasoning_summary', '')}")

        except ImportError:
            # Fallback without rich
            print(json.dumps(result, indent=2, default=str))

    # -- Properties ----------------------------------------------------------

    @property
    def tick_count(self) -> int:
        return self._tick_count

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def knowledge_graph(self) -> KnowledgeGraph:
        return self._knowledge_graph

    @property
    def config(self) -> ArchitectConfig:
        return self._config
