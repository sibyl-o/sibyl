"""Unified state collector — reads all Sibyl data sources into one snapshot.

Data sources:
  - data/paper_*_state.json — equity, positions, kill switches
  - data/allocation.json — portfolio allocation weights
  - data/settlements.jsonl — settlement outcomes
  - data/refit_triggers/*.json — Bayesian refit trigger state
  - data/llm_budget.json — LLM API spending
  - data/supervisor_state.json — supervisor state
  - ModelRegistry — configured JSON or PostgreSQL model registry
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.supervisor.checkpoint_metrics import checkpoint_metrics

logger = logging.getLogger(__name__)

# Map paper state filenames to domains (same as watcher)
_PAPER_STATE_PATTERNS: dict[str, str] = {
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


@dataclass
class DomainSnapshot:
    """Point-in-time state for a single domain."""

    domain: str
    equity_cents: int = 0
    initial_equity_cents: int = 100_000
    drawdown_pct: float = 0.0
    trade_count: int = 0
    winning_trades: int = 0
    win_rate: float = 0.0
    n_positions: int = 0
    realized_pnl_cents: int = 0
    unrealized_pnl_cents: int = 0
    kill_switch: bool = False
    state_files: list[str] = field(default_factory=list)


@dataclass
class SystemSnapshot:
    """Unified point-in-time snapshot of the entire Sibyl system."""

    timestamp: str = ""
    domains: dict[str, DomainSnapshot] = field(default_factory=dict)
    allocation: dict[str, Any] = field(default_factory=dict)
    llm_budget: dict[str, Any] = field(default_factory=dict)
    supervisor_state: dict[str, Any] = field(default_factory=dict)
    model_registry: list[dict[str, Any]] = field(default_factory=list)
    refit_triggers: dict[str, dict[str, Any]] = field(default_factory=dict)
    settlements: list[dict[str, Any]] = field(default_factory=list)
    runtime: dict[str, Any] = field(default_factory=dict)

    @property
    def active_domains(self) -> list[str]:
        """Domains with at least one trade."""
        return [d for d, s in self.domains.items() if s.trade_count > 0]

    @property
    def has_positions(self) -> bool:
        """Whether any domain has open positions."""
        return any(s.n_positions > 0 for s in self.domains.values())

    @property
    def any_kill_switch(self) -> bool:
        """Whether any domain's kill switch is active."""
        return any(s.kill_switch for s in self.domains.values())

    @property
    def max_drawdown_pct(self) -> float:
        """Worst drawdown across all domains."""
        if not self.domains:
            return 0.0
        return max(s.drawdown_pct for s in self.domains.values())


class StateCollector:
    """Reads all Sibyl JSON/JSONL data sources into a SystemSnapshot."""

    def __init__(self, data_dir: str | Path = "data") -> None:
        self._data_dir = Path(data_dir)

    def collect(self) -> SystemSnapshot:
        """Collect a full system snapshot from all data sources."""
        snapshot = SystemSnapshot(
            timestamp=datetime.now(UTC).isoformat(),
        )

        snapshot.domains = self._collect_paper_states()
        snapshot.allocation = self._read_json(self._data_dir / "allocation.json")
        snapshot.llm_budget = self._read_json(self._data_dir / "llm_budget.json")
        snapshot.supervisor_state = self._read_json(
            self._data_dir / "supervisor_state.json",
        )
        snapshot.model_registry = self._collect_model_registry()
        snapshot.refit_triggers = self._collect_refit_triggers()
        snapshot.settlements = self._collect_settlements(limit=200)
        from sibyl.supervisor.runtime_receipts import runtime_status

        snapshot.runtime = runtime_status()

        return snapshot

    # -- Paper states --------------------------------------------------------

    def _collect_paper_states(self) -> dict[str, DomainSnapshot]:
        """Load all paper_*_state.json files → per-domain snapshots."""
        domain_snapshots: dict[str, DomainSnapshot] = {}

        # Versioned paper states (paper_state_v11.json etc.)
        for path in sorted(self._data_dir.glob("paper_state_*.json")):
            data = self._read_json(path)
            if not data:
                continue
            stem = path.stem.lower()
            domain = "weather" if "weather" in stem else "crypto"
            self._merge_paper_state(domain_snapshots, domain, data, path.name)

        # Domain-specific paper states
        for filename, domain in _PAPER_STATE_PATTERNS.items():
            path = self._data_dir / filename
            if not path.exists():
                continue
            data = self._read_json(path)
            if not data:
                continue
            self._merge_paper_state(domain_snapshots, domain, data, filename)

        return domain_snapshots

    @staticmethod
    def _merge_paper_state(
        snapshots: dict[str, DomainSnapshot],
        domain: str,
        data: dict[str, Any],
        filename: str,
    ) -> None:
        """Merge a paper state file into the domain snapshot."""
        metrics = checkpoint_metrics(data)
        initial = metrics["initial_equity_cents"]
        unrealized = metrics["unrealized_pnl_cents"]
        realized = metrics["realized_pnl_cents"]
        equity = metrics["equity_cents"]
        trade_count = data.get("trade_count", 0)
        winning = data.get("winning_trades", 0)
        positions = data.get("positions", {})
        kill_switch = metrics["kill_switch"]
        drawdown_pct = metrics["drawdown_pct"]

        win_rate = winning / trade_count if trade_count > 0 else 0.0

        if domain in snapshots:
            existing = snapshots[domain]
            existing.equity_cents += equity - initial  # net P&L additive
            existing.drawdown_pct = max(existing.drawdown_pct, drawdown_pct)
            existing.trade_count += trade_count
            existing.winning_trades += winning
            existing.win_rate = (
                existing.winning_trades / existing.trade_count if existing.trade_count > 0 else 0.0
            )
            existing.n_positions += len(positions)
            existing.realized_pnl_cents += realized
            existing.unrealized_pnl_cents += unrealized
            existing.kill_switch = existing.kill_switch or kill_switch
            existing.state_files.append(filename)
        else:
            snapshots[domain] = DomainSnapshot(
                domain=domain,
                equity_cents=equity,
                initial_equity_cents=initial,
                drawdown_pct=drawdown_pct,
                trade_count=trade_count,
                winning_trades=winning,
                win_rate=win_rate,
                n_positions=len(positions),
                realized_pnl_cents=realized,
                unrealized_pnl_cents=unrealized,
                kill_switch=kill_switch,
                state_files=[filename],
            )

    # -- Model registry ------------------------------------------------------

    def _collect_model_registry(self) -> list[dict[str, Any]]:
        """Use the serving registry's backend and serialization contract."""
        from sibyl.models.registry import ModelRegistry

        try:
            registry = ModelRegistry(path=self._data_dir.parent / "models" / "registry.json")
            return [asdict(entry) for entry in registry.list_all()]
        except Exception:
            # An unavailable source is unknown; never substitute a stale JSON
            # mirror for the configured PG authority.
            logger.warning("Architect model registry unavailable", exc_info=True)
            return []

    # -- Refit triggers ------------------------------------------------------

    def _collect_refit_triggers(self) -> dict[str, dict[str, Any]]:
        """Read all refit trigger state files."""
        triggers_dir = self._data_dir / "refit_triggers"
        if not triggers_dir.is_dir():
            return {}

        result: dict[str, dict[str, Any]] = {}
        for path in triggers_dir.glob("*.json"):
            domain = path.stem
            data = self._read_json(path)
            if data:
                result[domain] = data
        return result

    # -- Settlements ---------------------------------------------------------

    def _collect_settlements(self, limit: int = 200) -> list[dict[str, Any]]:
        """Read recent settlements from JSONL."""
        # Try both locations (LiveTrader writes to logs/, legacy in data/)
        for rel in [
            Path("logs") / "trading" / "settlements.jsonl",
            Path("settlements.jsonl"),
        ]:
            path = self._data_dir.parent / rel if "logs" in str(rel) else self._data_dir / rel
            if path.exists():
                return self._read_jsonl_tail(path, limit)
        return []

    # -- Helpers -------------------------------------------------------------

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any]:
        """Read a JSON file, returning empty dict on failure."""
        if not path.exists():
            return {}
        try:
            return dict(json.loads(path.read_text()))
        except (json.JSONDecodeError, OSError):
            logger.warning("Failed to read %s", path)
            return {}

    @staticmethod
    def _read_jsonl_tail(path: Path, limit: int) -> list[dict[str, Any]]:
        """Read last N lines of a JSONL file."""
        try:
            lines = path.read_text().strip().splitlines()
        except OSError:
            return []

        result = []
        for line in lines[-limit:]:
            if not line.strip():
                continue
            try:
                result.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return result
