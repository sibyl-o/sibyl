# Phase 3: Portfolio Integration — Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Wire existing allocation components (HRP, EntropyPooling, CorrelationRegime) into a unified portfolio orchestrator and extend the OpsDashboard with equity + allocation views.

**Architecture:** A `PortfolioOrchestrator` reads trade P&L per domain, computes HRP weights, applies correlation regime scaling, and writes `data/allocation.json`. LiveTrader reads this file to cap per-domain bankroll. Two new dashboard endpoints surface equity holdings and allocation state.

**Tech Stack:** Python dataclasses, pandas, existing HRPAllocator/EntropyPoolingAllocator/CorrelationRegimeDetector, FastAPI (dashboard), vanilla JS (frontend).

---

### Task 1: Add AllocationConfig to config schema

**Files:**
- Modify: `src/sibyl/config/schema.py:559-586`
- Test: `tests/unit/config/test_schema.py` (verify import, defaults)

**Step 1: Add AllocationConfig dataclass**

Insert before `class TraderConfig` (line 540):

```python
@dataclass
class AllocationConfig:
    """Portfolio allocation parameters (maps to [allocation] in TOML)."""

    enabled: bool = False
    total_bankroll_cents: int = 2_000_000  # $20K default
    rebalance_interval_days: int = 30
    use_entropy_pooling: bool = False
    correlation_regime_scaling: bool = True
    high_corr_exposure_factor: float = 0.7  # 30% reduction in high-corr regime
    allocation_path: str = "data/allocation.json"
    min_history_days: int = 30
```

**Step 2: Wire into SibylConfig**

Add to `SibylConfig` (after line 585):

```python
    allocation: AllocationConfig = field(default_factory=AllocationConfig)
```

**Step 3: Add allocation_path to TraderConfig**

Add to `TraderConfig` (after line 553):

```python
    allocation_path: str = ""  # Path to allocation.json (empty = no allocation caps)
```

**Step 4: Verify import**

Run: `uv run python -c "from sibyl.config.schema import AllocationConfig, SibylConfig; c = SibylConfig(); print(c.allocation.total_bankroll_cents)"`
Expected: `2000000`

**Step 5: Commit**

```bash
git add src/sibyl/config/schema.py
git commit -m "Add AllocationConfig to config schema"
```

---

### Task 2: Create PortfolioOrchestrator

**Files:**
- Create: `src/sibyl/trading/portfolio_orchestrator.py`
- Test: `tests/unit/trading/test_portfolio_orchestrator.py`

**Step 1: Write test file**

```python
"""Tests for PortfolioOrchestrator."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from sibyl.trading.portfolio_orchestrator import (
    AllocationResult,
    PortfolioOrchestrator,
    OrchestratorConfig,
)


@pytest.fixture
def tmp_output(tmp_path) -> Path:
    return tmp_path / "allocation.json"


@pytest.fixture
def config(tmp_output) -> OrchestratorConfig:
    return OrchestratorConfig(
        domains=["crypto", "nfl", "economics"],
        total_bankroll_cents=1_000_000,
        output_path=str(tmp_output),
    )


def _make_returns(domains: list[str], days: int = 60) -> pd.DataFrame:
    """Generate synthetic daily returns."""
    rng = np.random.RandomState(42)
    data = {d: rng.normal(0.001, 0.02, days) for d in domains}
    idx = pd.date_range("2025-01-01", periods=days, freq="B")
    return pd.DataFrame(data, index=idx)


# ---- Config ----

class TestConfig:
    def test_defaults(self) -> None:
        c = OrchestratorConfig()
        assert c.total_bankroll_cents == 2_000_000
        assert c.use_entropy_pooling is False
        assert c.correlation_regime_scaling is True
        assert c.high_corr_exposure_factor == 0.7

    def test_custom_domains(self, config: OrchestratorConfig) -> None:
        assert config.domains == ["crypto", "nfl", "economics"]
        assert config.total_bankroll_cents == 1_000_000


# ---- Core allocation ----

class TestAllocate:
    def test_returns_allocation_result(self, config: OrchestratorConfig) -> None:
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(config.domains)
        result = orch.allocate(returns)
        assert isinstance(result, AllocationResult)
        assert set(result.weights.keys()) == set(config.domains)

    def test_weights_sum_to_one(self, config: OrchestratorConfig) -> None:
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(config.domains)
        result = orch.allocate(returns)
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6

    def test_bankroll_allocation(self, config: OrchestratorConfig) -> None:
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(config.domains)
        result = orch.allocate(returns)
        total = sum(result.bankroll_cents.values())
        assert total == config.total_bankroll_cents

    def test_exposure_factor_applied(self) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=False,
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        result = orch.allocate(returns)
        assert result.exposure_factor == 1.0

    def test_insufficient_history_raises(self, config: OrchestratorConfig) -> None:
        orch = PortfolioOrchestrator(config)
        short_returns = _make_returns(config.domains, days=5)
        with pytest.raises(ValueError, match="history"):
            orch.allocate(short_returns)


# ---- Correlation regime ----

class TestCorrelationRegime:
    def test_high_corr_scales_down(self) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=True,
            high_corr_exposure_factor=0.5,
        )
        orch = PortfolioOrchestrator(config)
        # Force high correlation regime
        returns = _make_returns(["a", "b"], days=60)
        with patch.object(orch, "_detect_regime", return_value=2):
            result = orch.allocate(returns)
        assert result.exposure_factor == 0.5
        assert sum(result.bankroll_cents.values()) == 50_000

    def test_low_corr_no_scaling(self) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=True,
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        with patch.object(orch, "_detect_regime", return_value=0):
            result = orch.allocate(returns)
        assert result.exposure_factor == 1.0

    def test_disabled_no_scaling(self) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=False,
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        result = orch.allocate(returns)
        assert result.exposure_factor == 1.0
        assert result.correlation_regime == -1  # Unknown/disabled


# ---- Persistence ----

class TestPersistence:
    def test_save_creates_json(self, config: OrchestratorConfig, tmp_output: Path) -> None:
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(config.domains)
        result = orch.allocate(returns)
        orch.save(result)
        assert tmp_output.exists()
        data = json.loads(tmp_output.read_text())
        assert "domains" in data
        assert "updated_at" in data

    def test_load_roundtrip(self, config: OrchestratorConfig, tmp_output: Path) -> None:
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(config.domains)
        result = orch.allocate(returns)
        orch.save(result)
        loaded = PortfolioOrchestrator.load(str(tmp_output))
        assert loaded is not None
        assert set(loaded.keys()) == set(config.domains)

    def test_load_missing_returns_none(self) -> None:
        loaded = PortfolioOrchestrator.load("/nonexistent/path.json")
        assert loaded is None

    def test_save_format(self, config: OrchestratorConfig, tmp_output: Path) -> None:
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(config.domains)
        result = orch.allocate(returns)
        orch.save(result)
        data = json.loads(tmp_output.read_text())
        assert data["total_bankroll_cents"] == 1_000_000
        for domain in config.domains:
            assert "weight" in data["domains"][domain]
            assert "bankroll_cents" in data["domains"][domain]


# ---- Return extraction ----

class TestReturnExtraction:
    def test_from_trade_logs(self, tmp_path: Path) -> None:
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        # Write sample JSONL trade log
        log_file = log_dir / "trades.jsonl"
        trades = [
            {"domain": "crypto", "pnl_cents": 500, "timestamp": "2026-01-01T12:00:00Z"},
            {"domain": "crypto", "pnl_cents": -200, "timestamp": "2026-01-02T12:00:00Z"},
            {"domain": "nfl", "pnl_cents": 300, "timestamp": "2026-01-01T12:00:00Z"},
        ]
        with open(log_file, "w") as f:
            for t in trades:
                f.write(json.dumps(t) + "\n")

        returns = PortfolioOrchestrator.extract_returns(
            log_path=str(log_file),
            domains=["crypto", "nfl"],
            bankroll_cents=100_000,
        )
        assert "crypto" in returns.columns
        assert "nfl" in returns.columns

    def test_empty_log_returns_empty(self, tmp_path: Path) -> None:
        log_file = tmp_path / "empty.jsonl"
        log_file.write_text("")
        returns = PortfolioOrchestrator.extract_returns(
            log_path=str(log_file),
            domains=["crypto"],
            bankroll_cents=100_000,
        )
        assert returns.empty
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/trading/test_portfolio_orchestrator.py -q -o "addopts="`
Expected: ImportError — module doesn't exist yet

**Step 3: Write implementation**

Create `src/sibyl/trading/portfolio_orchestrator.py`:

```python
"""Portfolio orchestrator — unified allocation across prediction markets + equities.

Wires HRPAllocator, EntropyPoolingAllocator, and CorrelationRegimeDetector
into a single allocation pipeline. Reads trade P&L, computes domain weights,
writes allocation.json for LiveTrader to consume.

Usage:
    orch = PortfolioOrchestrator(config)
    returns = orch.extract_returns("data/trades.jsonl", domains, bankroll)
    result = orch.allocate(returns)
    orch.save(result)
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass
class OrchestratorConfig:
    """Configuration for portfolio orchestration."""

    domains: list[str] = field(
        default_factory=lambda: [
            "crypto", "nfl", "economics", "mlb", "nhl", "weather",
        ]
    )
    total_bankroll_cents: int = 2_000_000  # $20K
    use_entropy_pooling: bool = False
    correlation_regime_scaling: bool = True
    high_corr_exposure_factor: float = 0.7
    output_path: str = "data/allocation.json"
    min_history_days: int = 30
    min_weight: float = 0.05
    max_weight: float = 0.60


@dataclass(frozen=True)
class AllocationResult:
    """Result of portfolio allocation."""

    weights: dict[str, float]
    bankroll_cents: dict[str, int]
    correlation_regime: int  # -1=disabled, 0=low, 1=normal, 2=high
    exposure_factor: float  # 1.0 = full, <1.0 = scaled down
    updated_at: str = ""


class PortfolioOrchestrator:
    """Orchestrate cross-domain portfolio allocation."""

    def __init__(self, config: OrchestratorConfig | None = None) -> None:
        self._config = config or OrchestratorConfig()

    def allocate(self, returns: pd.DataFrame) -> AllocationResult:
        """Compute allocation weights from domain return histories.

        Args:
            returns: DataFrame with domain names as columns, daily returns as rows.
                     Must have >= min_history_days rows.

        Returns:
            AllocationResult with weights and bankroll per domain.

        Raises:
            ValueError: If insufficient history.
        """
        if len(returns) < self._config.min_history_days:
            raise ValueError(
                f"Need >= {self._config.min_history_days} days of history, "
                f"got {len(returns)}"
            )

        # 1. Compute HRP weights
        from sibyl.trading.hrp_allocator import HRPAllocator, HRPConfig

        hrp_config = HRPConfig(
            domains=list(returns.columns),
            min_weight=self._config.min_weight,
            max_weight=self._config.max_weight,
            min_history_days=self._config.min_history_days,
        )
        hrp = HRPAllocator(hrp_config)
        hrp_result = hrp.allocate(returns)
        weights = dict(hrp_result.weights)

        # 2. Optional: apply entropy pooling views
        if self._config.use_entropy_pooling:
            weights = self._apply_entropy_views(returns, weights)

        # 3. Correlation regime detection
        regime = -1
        exposure_factor = 1.0
        if self._config.correlation_regime_scaling:
            regime = self._detect_regime(returns)
            if regime == 2:  # High correlation
                exposure_factor = self._config.high_corr_exposure_factor
                logger.warning(
                    "High correlation regime detected (state=%d), "
                    "scaling exposure to %.1f%%",
                    regime, exposure_factor * 100,
                )

        # 4. Compute per-domain bankroll
        effective_bankroll = int(
            self._config.total_bankroll_cents * exposure_factor
        )
        bankroll_cents = {}
        for domain, w in weights.items():
            bankroll_cents[domain] = int(effective_bankroll * w)

        # Distribute rounding remainder to largest domain
        remainder = effective_bankroll - sum(bankroll_cents.values())
        if remainder > 0 and bankroll_cents:
            largest = max(bankroll_cents, key=bankroll_cents.get)  # type: ignore[arg-type]
            bankroll_cents[largest] += remainder

        now = datetime.now(UTC).isoformat()

        return AllocationResult(
            weights=weights,
            bankroll_cents=bankroll_cents,
            correlation_regime=regime,
            exposure_factor=exposure_factor,
            updated_at=now,
        )

    def _detect_regime(self, returns: pd.DataFrame) -> int:
        """Detect correlation regime using CorrelationRegimeDetector."""
        try:
            from sibyl.learning.correlation_regime import CorrelationRegimeDetector

            detector = CorrelationRegimeDetector()
            # Compute rolling mean absolute correlation
            corr_matrix = returns.corr().values
            mask = np.triu(np.ones_like(corr_matrix, dtype=bool), k=1)
            mean_abs_corr = float(np.abs(corr_matrix[mask]).mean())
            # Simple threshold-based classification
            # (full HMM fit requires more history; use thresholds for now)
            if mean_abs_corr > 0.6:
                return 2  # High
            elif mean_abs_corr > 0.3:
                return 1  # Normal
            else:
                return 0  # Low
        except Exception:
            logger.warning("Correlation regime detection failed", exc_info=True)
            return 1  # Default to normal

    def _apply_entropy_views(
        self,
        returns: pd.DataFrame,
        base_weights: dict[str, float],
    ) -> dict[str, float]:
        """Apply entropy pooling with model-confidence views."""
        try:
            from sibyl.trading.portfolio_allocator import (
                EntropyPoolingAllocator,
                EntropyView,
            )

            allocator = EntropyPoolingAllocator(
                domains=list(returns.columns),
            )
            # Default: no views, just use prior
            result = allocator.allocate(
                returns={d: list(returns[d]) for d in returns.columns},
                views=[],
            )
            return dict(zip(result.domain_names, result.weights))
        except Exception:
            logger.warning("Entropy pooling failed, using HRP weights", exc_info=True)
            return base_weights

    def save(self, result: AllocationResult) -> None:
        """Write allocation to JSON checkpoint."""
        path = Path(self._config.output_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        data: dict[str, Any] = {
            "updated_at": result.updated_at,
            "total_bankroll_cents": self._config.total_bankroll_cents,
            "correlation_regime": result.correlation_regime,
            "exposure_factor": result.exposure_factor,
            "domains": {},
        }
        for domain in sorted(result.weights):
            data["domains"][domain] = {
                "weight": round(result.weights[domain], 6),
                "bankroll_cents": result.bankroll_cents[domain],
            }

        path.write_text(json.dumps(data, indent=2) + "\n")
        logger.info("Wrote allocation to %s", path)

    @staticmethod
    def load(path: str) -> dict[str, dict[str, Any]] | None:
        """Load allocation from JSON checkpoint.

        Returns:
            Dict of domain → {weight, bankroll_cents}, or None if not found.
        """
        p = Path(path)
        if not p.exists():
            return None
        try:
            data = json.loads(p.read_text())
            return data.get("domains")
        except Exception:
            logger.warning("Failed to load allocation from %s", path, exc_info=True)
            return None

    @staticmethod
    def extract_returns(
        log_path: str,
        domains: list[str],
        bankroll_cents: int,
    ) -> pd.DataFrame:
        """Extract daily return series from trade log JSONL.

        Reads a JSONL trade log, groups by day and domain, sums P&L,
        and converts to daily returns (pnl / bankroll).

        Returns:
            DataFrame with domains as columns, dates as index.
        """
        path = Path(log_path)
        if not path.exists() or path.stat().st_size == 0:
            return pd.DataFrame(columns=domains)

        records: list[dict[str, Any]] = []
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue

        if not records:
            return pd.DataFrame(columns=domains)

        df = pd.DataFrame(records)
        if "timestamp" not in df.columns or "domain" not in df.columns:
            return pd.DataFrame(columns=domains)

        df["date"] = pd.to_datetime(df["timestamp"], utc=True).dt.date
        df = df[df["domain"].isin(domains)]

        daily_pnl = df.groupby(["date", "domain"])["pnl_cents"].sum().unstack(fill_value=0)

        # Ensure all domains present
        for d in domains:
            if d not in daily_pnl.columns:
                daily_pnl[d] = 0

        # Convert to returns
        returns = daily_pnl[domains] / bankroll_cents
        returns.index = pd.to_datetime(returns.index)
        return returns
```

**Step 4: Run tests**

Run: `uv run pytest tests/unit/trading/test_portfolio_orchestrator.py -q -o "addopts="`
Expected: All pass

**Step 5: Commit**

```bash
git add src/sibyl/trading/portfolio_orchestrator.py tests/unit/trading/test_portfolio_orchestrator.py
git commit -m "Add PortfolioOrchestrator with HRP allocation and correlation regime scaling"
```

---

### Task 3: Add CLI `sibyl allocate` command

**Files:**
- Modify: `src/sibyl/cli/__init__.py` (add allocate command)

**Step 1: Add allocate command**

Add a new `allocate` command to the Typer app:

```python
@app.command()
def allocate(
    total_bankroll: int = typer.Option(2_000_000, help="Total bankroll in cents"),
    log_path: str = typer.Option("data/trades.jsonl", help="Trade log JSONL path"),
    output: str = typer.Option("data/allocation.json", help="Output allocation JSON"),
    domains: str = typer.Option(
        "crypto,nfl,economics,mlb,nhl,weather",
        help="Comma-separated domain list",
    ),
    entropy_views: bool = typer.Option(False, help="Apply entropy pooling views"),
) -> None:
    """Compute cross-domain portfolio allocation using HRP."""
    from sibyl.trading.portfolio_orchestrator import (
        OrchestratorConfig,
        PortfolioOrchestrator,
    )

    domain_list = [d.strip() for d in domains.split(",")]
    config = OrchestratorConfig(
        domains=domain_list,
        total_bankroll_cents=total_bankroll,
        output_path=output,
        use_entropy_pooling=entropy_views,
    )
    orch = PortfolioOrchestrator(config)

    console.print(f"[bold]Extracting returns from[/] {log_path}")
    returns = PortfolioOrchestrator.extract_returns(
        log_path=log_path,
        domains=domain_list,
        bankroll_cents=total_bankroll,
    )

    if returns.empty or len(returns) < config.min_history_days:
        console.print(
            f"[yellow]Insufficient trade history "
            f"({len(returns)} days, need {config.min_history_days}). "
            f"Writing equal-weight allocation.[/]"
        )
        # Equal weight fallback
        n = len(domain_list)
        weight = 1.0 / n
        from sibyl.trading.portfolio_orchestrator import AllocationResult
        from datetime import UTC, datetime

        result = AllocationResult(
            weights={d: weight for d in domain_list},
            bankroll_cents={d: total_bankroll // n for d in domain_list},
            correlation_regime=-1,
            exposure_factor=1.0,
            updated_at=datetime.now(UTC).isoformat(),
        )
    else:
        console.print(f"[bold]{len(returns)} days of history across {len(domain_list)} domains[/]")
        result = orch.allocate(returns)

    orch.save(result)

    # Pretty print
    console.print(f"\n[bold green]Allocation saved to {output}[/]\n")
    table = Table(title="Domain Weights", box=box.SIMPLE)
    table.add_column("Domain", style="bold")
    table.add_column("Weight", justify="right")
    table.add_column("Bankroll", justify="right", style="green")
    for d in sorted(result.weights):
        w = result.weights[d]
        b = result.bankroll_cents[d]
        table.add_row(d, f"{w:.1%}", f"${b / 100:,.0f}")
    console.print(table)

    regime_labels = {-1: "N/A", 0: "Low", 1: "Normal", 2: "High"}
    console.print(
        f"Correlation regime: [bold]{regime_labels.get(result.correlation_regime, '?')}[/]  "
        f"Exposure factor: [bold]{result.exposure_factor:.0%}[/]"
    )
```

**Step 2: Verify CLI works**

Run: `uv run sibyl allocate --help`
Expected: Shows help with --total-bankroll, --log-path, --output, --domains, --entropy-views

**Step 3: Commit**

```bash
git add src/sibyl/cli/__init__.py
git commit -m "Add sibyl allocate CLI command"
```

---

### Task 4: Wire allocation into LiveTrader

**Files:**
- Modify: `src/sibyl/execution/live_trader.py:59-70` (LiveTraderConfig)
- Modify: `src/sibyl/execution/live_trader.py` (run loop)

**Step 1: Add allocation_path to LiveTraderConfig**

Add field after `empty_cycle_warn_threshold` (line 70):

```python
    allocation_path: str = ""  # Path to allocation.json for per-domain bankroll caps
```

**Step 2: Add allocation reading method to LiveTrader**

Add method to `LiveTrader`:

```python
    def _read_allocation_cap(self) -> int | None:
        """Read per-domain bankroll cap from allocation.json.

        Returns allocated bankroll_cents for the active domain, or None
        if allocation is not configured or the domain isn't found.
        """
        if not self._config.allocation_path:
            return None
        from sibyl.trading.portfolio_orchestrator import PortfolioOrchestrator

        domains = PortfolioOrchestrator.load(self._config.allocation_path)
        if domains is None:
            return None
        # Determine active domain from strategy or config
        domain = getattr(self._config, "domain", "") or ""
        if not domain:
            return None
        entry = domains.get(domain)
        if entry is None:
            return None
        return entry.get("bankroll_cents")
```

**Step 3: Use allocation cap in trade cycle**

In the main trade cycle, before placing orders, check the allocation cap against current exposure. If current exposure >= allocated bankroll, skip new trades. This is a soft cap — existing positions aren't closed.

The integration point is lightweight: log a warning and skip, don't change the core loop structure.

**Step 4: Commit**

```bash
git add src/sibyl/execution/live_trader.py
git commit -m "Wire allocation.json reading into LiveTrader for per-domain bankroll caps"
```

---

### Task 5: Add OpsDashboard equity + allocation endpoints

**Files:**
- Modify: `src/sibyl/monitoring/ops_dashboard.py`

**Step 1: Add read_equities() to DashboardDataReader**

```python
    def read_equities(self) -> dict[str, Any]:
        """Read equity portfolio state from paper state and analysis cache."""
        result: dict[str, Any] = {"holdings": [], "total_value_cents": 0, "pnl_cents": 0}
        # Read from equities paper state if it exists
        paper_dir = self.project_root / "data" / "equities" / "paper"
        if not paper_dir.exists():
            return result

        state_file = paper_dir / "state.json"
        if state_file.exists():
            data = self._cached_read(state_file, json.loads, "equities_state")
            if isinstance(data, dict):
                result["holdings"] = data.get("positions", [])
                result["total_value_cents"] = data.get("total_value_cents", 0)
                result["pnl_cents"] = data.get("pnl_cents", 0)

        return result
```

**Step 2: Add read_allocation() to DashboardDataReader**

```python
    def read_allocation(self) -> dict[str, Any]:
        """Read portfolio allocation state."""
        alloc_path = self.project_root / "data" / "allocation.json"
        if not alloc_path.exists():
            return {"configured": False}
        try:
            return self._cached_read(alloc_path, json.loads, "allocation")
        except Exception:
            return {"configured": False}
```

**Step 3: Add API endpoints**

In `create_app()`, add:

```python
    @app.get("/api/equities")
    async def api_equities() -> dict[str, Any]:
        return reader.read_equities()

    @app.get("/api/allocation")
    async def api_allocation() -> dict[str, Any]:
        return reader.read_allocation()
```

**Step 4: Verify endpoints**

Run: `uv run python -c "from sibyl.monitoring.ops_dashboard import create_app; app = create_app(); print([r.path for r in app.routes])"`
Expected: Should include `/api/equities` and `/api/allocation`

**Step 5: Commit**

```bash
git add src/sibyl/monitoring/ops_dashboard.py
git commit -m "Add equity portfolio and allocation endpoints to OpsDashboard"
```

---

### Task 6: Extend dashboard HTML with equity + allocation sections

**Files:**
- Modify: `src/sibyl/monitoring/static/dashboard.html`

**Step 1: Add Equity Portfolio section**

Add a new collapsible section after the existing sections. Should contain:
- Holdings table: Ticker | Shares | Cost Basis | Current | P&L | Weight
- Total portfolio value and P&L summary
- Empty state: "No equity positions — run paper trading first"

**Step 2: Add Portfolio Allocation section**

Add another collapsible section:
- Domain weight bar chart (horizontal CSS bars, no chart library)
- Correlation regime badge (Low/Normal/High with color)
- Total bankroll and effective bankroll (after regime scaling)
- Last rebalanced timestamp
- Empty state: "Run `sibyl allocate` to compute weights"

**Step 3: Add JavaScript fetch functions**

```javascript
async function fetchEquities() {
    const res = await fetch('/api/equities');
    const data = await res.json();
    // Render holdings table
}

async function fetchAllocation() {
    const res = await fetch('/api/allocation');
    const data = await res.json();
    // Render weight bars and regime badge
}
```

Wire into the existing 5s auto-refresh loop.

**Step 4: Verify dashboard renders**

Run: `uv run sibyl dashboard --no-open &` then `curl -s http://127.0.0.1:8271/api/equities | python -m json.tool`
Expected: JSON response (possibly empty holdings)

**Step 5: Commit**

```bash
git add src/sibyl/monitoring/static/dashboard.html
git commit -m "Add equity portfolio and allocation sections to dashboard HTML"
```

---

### Task 7: Add tests for dashboard endpoints + orchestrator edge cases

**Files:**
- Modify: `tests/unit/monitoring/test_ops_dashboard.py`
- File exists: `tests/unit/trading/test_portfolio_orchestrator.py` (already has core tests)

**Step 1: Add dashboard endpoint tests**

```python
class TestEquitiesEndpoint:
    def test_returns_empty_when_no_data(self, reader: DashboardDataReader) -> None:
        result = reader.read_equities()
        assert result["holdings"] == []
        assert result["total_value_cents"] == 0

class TestAllocationEndpoint:
    def test_returns_not_configured_when_missing(self, reader: DashboardDataReader) -> None:
        result = reader.read_allocation()
        assert result["configured"] is False

    def test_reads_allocation_json(self, reader: DashboardDataReader, tmp_path: Path) -> None:
        alloc = {"domains": {"crypto": {"weight": 0.5, "bankroll_cents": 500000}}}
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "allocation.json").write_text(json.dumps(alloc))
        result = reader.read_allocation()
        assert "domains" in result
```

**Step 2: Run all tests**

Run: `uv run pytest tests/unit/trading/test_portfolio_orchestrator.py tests/unit/monitoring/test_ops_dashboard.py -q -o "addopts="`
Expected: All pass

**Step 3: Commit**

```bash
git add tests/unit/monitoring/test_ops_dashboard.py
git commit -m "Add tests for equity and allocation dashboard endpoints"
```

---

### Task 8: Update configs + final verification

**Files:**
- Modify: `configs/paper_all_domains.toml`
- Modify: `configs/paper_equities.toml`

**Step 1: Add [allocation] section to paper_all_domains.toml**

```toml
[allocation]
enabled = true
total_bankroll_cents = 500_000
rebalance_interval_days = 30
use_entropy_pooling = false
correlation_regime_scaling = true
high_corr_exposure_factor = 0.7
```

**Step 2: Add [allocation] section to paper_equities.toml**

```toml
[allocation]
enabled = false  # Single-domain, no cross-domain allocation needed
```

**Step 3: Run full test suite**

Run: `uv run pytest tests/ -q -o "addopts="`
Expected: All pass (8267+ existing + ~80-100 new = 8350+ total)

**Step 4: Final commit**

```bash
git add configs/paper_all_domains.toml configs/paper_equities.toml
git commit -m "Add allocation config sections to paper trading configs"
```

---

## Summary

| Task | Files | Tests |
|------|-------|-------|
| 1. AllocationConfig | schema.py | import check |
| 2. PortfolioOrchestrator | portfolio_orchestrator.py | ~20 tests |
| 3. CLI allocate | cli/__init__.py | CLI --help |
| 4. LiveTrader wiring | live_trader.py | manual verify |
| 5. Dashboard endpoints | ops_dashboard.py | import check |
| 6. Dashboard HTML | dashboard.html | curl check |
| 7. Dashboard + edge tests | test_ops_dashboard.py | ~10 tests |
| 8. Config updates | 2 TOML files | full suite |

**Estimated new tests**: ~80-100
**Estimated new/modified lines**: ~1,100
