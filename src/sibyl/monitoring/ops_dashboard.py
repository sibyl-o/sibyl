"""Ops dashboard — lightweight FastAPI read-only view of Sibyl state.

Reads JSON/JSONL checkpoints, trade logs, model registry, IPC files,
and research categories. No database, no build toolchain, no npm.

Usage:
    sibyl dashboard [--port 8271] [--host 127.0.0.1] [--no-open]
"""

from __future__ import annotations

import json
import math
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# DashboardDataReader — file-backed data with mtime caching
# ---------------------------------------------------------------------------

_CacheEntry = tuple[float, float, Any]  # (mtime, mono_ts, data)


class DashboardDataReader:
    """Reads Sibyl JSON/JSONL data sources with mtime + TTL caching."""

    def __init__(
        self,
        project_root: Path,
        ipc_dir: Path = Path("/tmp/sibyl-dx"),
        cache_ttl_s: float = 2.0,
    ) -> None:
        self.project_root = project_root
        self.ipc_dir = ipc_dir
        self._cache_ttl_s = cache_ttl_s
        self._cache: dict[str, _CacheEntry] = {}

    # -- cache helpers -------------------------------------------------------

    def _cached_read(
        self, path: Path, parser: Any, cache_key: str | None = None
    ) -> Any:
        """Read *path* through *parser* with mtime + TTL cache."""
        key = cache_key or str(path)
        now = time.monotonic()

        # Check cache
        entry = self._cache.get(key)
        if entry is not None:
            cached_mtime, cached_ts, cached_data = entry
            if (now - cached_ts) < self._cache_ttl_s:
                return cached_data
            # TTL expired — check mtime
            try:
                current_mtime = path.stat().st_mtime
            except OSError:
                return cached_data  # file gone — serve stale
            if current_mtime == cached_mtime:
                # File unchanged — refresh timestamp, return cached
                self._cache[key] = (cached_mtime, now, cached_data)
                return cached_data

        # Cache miss or stale — read
        try:
            data = parser(path)
            mtime = path.stat().st_mtime
        except OSError:
            return parser(None)  # file doesn't exist
        self._cache[key] = (mtime, now, data)
        return data

    # -- paper states --------------------------------------------------------

    def read_paper_states(self) -> list[dict[str, Any]]:
        """Glob paper_state_v*.json, compute per-version metrics."""
        data_dir = self.project_root / "data"
        if not data_dir.is_dir():
            return []

        files = sorted(data_dir.glob("paper_state_v*.json"))
        results: list[dict[str, Any]] = []
        for f in files:
            parsed = self._cached_read(f, self._parse_paper_state)
            if parsed is not None:
                results.append(parsed)
        return results

    @staticmethod
    def _parse_paper_state(path: Path | None) -> dict[str, Any] | None:
        if path is None or not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            return None

        # Extract version from filename: paper_state_v11.json → "v11"
        stem = path.stem  # "paper_state_v11"
        version = stem.replace("paper_state_", "")

        initial = raw.get("initial_equity_cents", 0)
        cash = raw.get("cash_cents", 0)
        realized = raw.get("realized_pnl_cents", 0)
        unrealized = raw.get("unrealized_pnl_cents", 0)
        trade_count = raw.get("trade_count", 0)
        winning = raw.get("winning_trades", 0)
        positions = raw.get("positions", {})
        pnl_history = raw.get("pnl_history", [])

        total_pnl_cents = realized + unrealized
        win_rate = (winning / trade_count * 100) if trade_count > 0 else 0.0

        # Compute risk metrics from equity history
        equity_series = [h.get("equity_cents", 0) for h in pnl_history]
        metrics = _compute_metrics(equity_series, initial)

        return {
            "version": version,
            "initial_equity_cents": initial,
            "cash_cents": cash,
            "realized_pnl_cents": realized,
            "unrealized_pnl_cents": unrealized,
            "total_pnl_cents": total_pnl_cents,
            "total_pnl_pct": (total_pnl_cents / initial * 100) if initial else 0.0,
            "trade_count": trade_count,
            "winning_trades": winning,
            "win_rate": round(win_rate, 1),
            "open_positions": len(positions),
            "positions": positions,
            "pnl_history": pnl_history,
            "start_time": raw.get("start_time"),
            "sharpe": metrics["sharpe"],
            "sortino": metrics["sortino"],
            "calmar": metrics["calmar"],
            "max_drawdown_pct": metrics["max_drawdown_pct"],
        }

    # -- trade logs ----------------------------------------------------------

    def read_trade_log(
        self, log_dir: str = "logs/trading", limit: int = 200
    ) -> list[dict[str, Any]]:
        """Read most recent lines from trade JSONL files."""
        results: list[dict[str, Any]] = []
        base = self.project_root / log_dir

        # Also check versioned dirs: logs/trading_v11, etc.
        candidates = [base]
        if base.parent.is_dir():
            candidates.extend(
                sorted(base.parent.glob(f"{base.name}_v*"), reverse=True)
            )

        for cand in candidates:
            jsonl = cand / "trades.jsonl"
            if jsonl.is_file():
                entries = self._cached_read(
                    jsonl,
                    lambda p: self._tail_jsonl(p, limit),
                    cache_key=f"trades:{jsonl}",
                )
                results.extend(entries)
                if len(results) >= limit:
                    break

        # Sort by timestamp descending, limit
        results.sort(key=lambda r: r.get("timestamp", ""), reverse=True)
        return results[:limit]

    @staticmethod
    def _tail_jsonl(path: Path | None, limit: int = 200) -> list[dict[str, Any]]:
        """Read last *limit* lines of a JSONL file efficiently."""
        if path is None or not path.is_file():
            return []

        lines: list[str] = []
        try:
            # Read from end — seek backwards for large files
            size = path.stat().st_size
            if size > 1_000_000:  # >1MB: seek from end
                with open(path, "rb") as f:
                    # Read last ~500KB (generous for 200 lines)
                    seek_pos = max(0, size - 500_000)
                    f.seek(seek_pos)
                    chunk = f.read().decode("utf-8", errors="replace")
                    lines = chunk.strip().splitlines()
                    if seek_pos > 0:
                        lines = lines[1:]  # drop partial first line
            else:
                lines = path.read_text().strip().splitlines()
        except OSError:
            return []

        entries: list[dict[str, Any]] = []
        for line in lines[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return entries

    # -- model registry ------------------------------------------------------

    def read_model_registry(self) -> list[dict[str, Any]]:
        """Parse models/registry.json."""
        path = self.project_root / "models" / "registry.json"
        result: list[dict[str, Any]] = self._cached_read(path, self._parse_model_registry)
        return result

    @staticmethod
    def _parse_model_registry(path: Path | None) -> list[dict[str, Any]]:
        if path is None or not path.is_file():
            return []
        try:
            raw = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            return []

        models: list[dict[str, Any]] = []
        for model_id, entry in raw.items():
            metrics = entry.get("metrics", {})
            models.append(
                {
                    "model_id": model_id,
                    "domain": entry.get("domain", ""),
                    "version": entry.get("version"),
                    "status": entry.get("status", ""),
                    "n_features": entry.get("n_features"),
                    "n_features_original": entry.get("n_features_original"),
                    "accuracy": metrics.get("accuracy"),
                    "auc": metrics.get("auc"),
                    "brier": metrics.get("brier"),
                    "trained_at": entry.get("trained_at"),
                    "description": entry.get("description"),
                }
            )
        return models

    # -- IPC status ----------------------------------------------------------

    def read_ipc_status(self) -> dict[str, Any]:
        """Check all /tmp/sibyl-dx/*.json files for health."""
        known_files = [
            "vol_regime.json",
            "vol_arb_summary.json",
            "hedge_weights.json",
            "metrics.json",
        ]
        now_utc = datetime.now(UTC)
        entries: list[dict[str, Any]] = []

        for name in known_files:
            path = self.ipc_dir / name
            info: dict[str, Any] = {"file": name, "exists": False}
            if path.is_file():
                info["exists"] = True
                try:
                    stat = path.stat()
                    mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
                    age_s = (now_utc - mtime).total_seconds()
                    info["age_seconds"] = round(age_s, 1)
                    info["stale"] = age_s > 300  # >5min = stale
                    info["last_updated"] = mtime.isoformat()
                    # Try to read content for key fields
                    try:
                        data = json.loads(path.read_text())
                        info["updated_at"] = data.get("updated_at")
                    except (json.JSONDecodeError, OSError):
                        pass
                except OSError:
                    pass
            entries.append(info)

        active = sum(1 for e in entries if e.get("exists"))
        stale = sum(1 for e in entries if e.get("stale"))
        return {
            "ipc_dir": str(self.ipc_dir),
            "active_files": active,
            "stale_files": stale,
            "files": entries,
        }

    # -- experiments ---------------------------------------------------------

    def read_experiments(self, limit: int = 50) -> list[dict[str, Any]]:
        """Read paper monitor experiment log."""
        path = self.project_root / "logs" / "trading" / "experiments.jsonl"
        result: list[dict[str, Any]] = self._cached_read(
            path,
            lambda p: self._tail_jsonl(p, limit),
            cache_key="experiments",
        )
        return result

    # -- research registry ---------------------------------------------------

    def read_research(self) -> dict[str, Any]:
        """Aggregate research category files."""
        cat_dir = self.project_root / "research" / "categories"
        if not cat_dir.is_dir():
            return {"total": 0, "implemented": 0, "proposed": 0, "categories": {}}

        result: dict[str, Any] = self._cached_read(
            cat_dir,
            self._parse_research,
            cache_key="research_registry",
        )
        return result

    @staticmethod
    def _parse_research(path: Path | None) -> dict[str, Any]:
        if path is None:
            return {"total": 0, "implemented": 0, "proposed": 0, "categories": {}}

        # path is actually the directory for research categories
        total = implemented = proposed = superseded = 0
        categories: dict[str, dict[str, int]] = {}

        for f in sorted(path.glob("*.json")):
            try:
                raw = json.loads(f.read_text())
            except (json.JSONDecodeError, OSError):
                continue
            cat_name = f.stem
            cat_impl = cat_prop = cat_super = 0
            for _slug, item in raw.items():
                status = item.get("status", "")
                if status == "implemented":
                    implemented += 1
                    cat_impl += 1
                elif status == "proposed":
                    proposed += 1
                    cat_prop += 1
                elif status == "superseded":
                    superseded += 1
                    cat_super += 1
                total += 1
            categories[cat_name] = {
                "implemented": cat_impl,
                "proposed": cat_prop,
                "superseded": cat_super,
                "total": cat_impl + cat_prop + cat_super,
            }

        return {
            "total": total,
            "implemented": implemented,
            "proposed": proposed,
            "superseded": superseded,
            "categories": categories,
        }

    # -- risk state (from paper state + IPC) ---------------------------------

    def read_risk_state(self) -> dict[str, Any]:
        """Derive risk state from paper states and IPC."""
        states = self.read_paper_states()
        ipc = self.read_ipc_status()

        # Check kill switch across active paper states
        kill_active = False
        for s in states:
            for _cid, pos in s.get("positions", {}).items():
                if isinstance(pos, dict) and pos.get("kill_switch_active"):
                    kill_active = True

        total_positions = sum(s.get("open_positions", 0) for s in states)

        return {
            "kill_switch_active": kill_active,
            "total_open_positions": total_positions,
            "ipc_active": ipc.get("active_files", 0),
            "ipc_stale": ipc.get("stale_files", 0),
            "active_versions": [s["version"] for s in states if s.get("open_positions", 0) > 0],
        }

    # -- equities ------------------------------------------------------------

    def read_equities(self) -> dict[str, Any]:
        """Read equity portfolio state from paper state and analysis cache."""
        result: dict[str, Any] = {"holdings": [], "total_value_cents": 0, "pnl_cents": 0}
        paper_dir = self.project_root / "data" / "equities" / "paper"
        if not paper_dir.exists():
            return result

        state_file = paper_dir / "state.json"
        if state_file.exists():
            data = self._cached_read(state_file, self._parse_equities_state, "equities_state")
            if isinstance(data, dict):
                result["holdings"] = data.get("positions", [])
                result["total_value_cents"] = data.get("total_value_cents", 0)
                result["pnl_cents"] = data.get("pnl_cents", 0)

        return result

    @staticmethod
    def _parse_equities_state(path: Path | None) -> dict[str, Any]:
        if path is None or not path.is_file():
            return {}
        try:
            data: dict[str, Any] = json.loads(path.read_text())
            return data
        except (json.JSONDecodeError, OSError):
            return {}

    # -- execution quality ---------------------------------------------------

    def read_execution_quality(self) -> dict[str, Any]:
        """Aggregate execution quality metrics from trade logs and paper states.

        Returns signal/order/fill counts, fill rate, edge distribution,
        and risk breach breakdown.
        """
        trades = self.read_trade_log(limit=500)
        states = self.read_paper_states()

        signals = 0
        orders = 0
        fills = 0
        blocked = 0
        edges: list[float] = []
        filled_edges: list[float] = []
        breaches_by_layer: dict[str, int] = {}

        for t in trades:
            event = t.get("event", t.get("type", ""))
            if event == "signal":
                signals += 1
                edge = t.get("edge_cents", t.get("data", {}).get("edge_cents"))
                if edge is not None:
                    edges.append(float(edge))
            elif event in ("order", "order_placed"):
                orders += 1
            elif event in ("fill", "filled", "trade"):
                fills += 1
                edge = t.get("edge_cents", t.get("data", {}).get("edge_cents"))
                if edge is not None:
                    filled_edges.append(float(edge))
            elif event in ("risk_blocked", "blocked"):
                blocked += 1
                layer = t.get("layer", t.get("data", {}).get("layer", "unknown"))
                breaches_by_layer[layer] = breaches_by_layer.get(layer, 0) + 1

        # Fall back to paper state totals if trade log is sparse
        if orders == 0:
            for s in states:
                orders += s.get("order_count", 0)
                fills += s.get("fill_count", s.get("trade_count", 0))

        fill_rate = fills / orders if orders > 0 else 0.0
        avg_edge = sum(edges) / len(edges) if edges else 0.0
        avg_filled_edge = sum(filled_edges) / len(filled_edges) if filled_edges else 0.0
        zero_edge_pct = (
            sum(1 for e in edges if e <= 0) / len(edges) * 100
            if edges else 0.0
        )

        return {
            "signals": signals,
            "orders": orders,
            "fills": fills,
            "blocked": blocked,
            "fill_rate": round(fill_rate, 4),
            "avg_edge_cents": round(avg_edge, 2),
            "avg_filled_edge_cents": round(avg_filled_edge, 2),
            "zero_edge_pct": round(zero_edge_pct, 1),
            "breaches_by_layer": breaches_by_layer,
            "edge_distribution": {
                "count": len(edges),
                "min": round(min(edges), 2) if edges else 0,
                "max": round(max(edges), 2) if edges else 0,
                "median": round(float(sorted(edges)[len(edges) // 2]), 2) if edges else 0,
            },
        }

    # -- allocation ----------------------------------------------------------

    def read_allocation(self) -> dict[str, Any]:
        """Read portfolio allocation state from allocation.json."""
        alloc_path = self.project_root / "data" / "allocation.json"
        if not alloc_path.exists():
            return {"configured": False}
        try:
            result: dict[str, Any] = self._cached_read(
                alloc_path, self._parse_allocation, "allocation",
            )
            return result
        except Exception:
            return {"configured": False}

    @staticmethod
    def _parse_allocation(path: Path | None) -> dict[str, Any]:
        if path is None or not path.is_file():
            return {"configured": False}
        try:
            data: dict[str, Any] = json.loads(path.read_text())
            data["configured"] = True
            return data
        except (json.JSONDecodeError, OSError):
            return {"configured": False}

    # -- overall status ------------------------------------------------------

    def read_status(self) -> dict[str, Any]:
        """Top-level system health summary (excludes deprecated versions)."""
        states = self.read_paper_states()
        ipc = self.read_ipc_status()
        models = self.read_model_registry()

        # Build deprecated set from model registry
        deprecated: set[str] = set()
        for m in models:
            if m.get("status") == "deprecated":
                mid = m.get("model_id", "")
                ver = mid.split("_", 1)[-1] if "_" in mid else ""
                if ver:
                    deprecated.add(ver)

        active = [s for s in states if s["version"] not in deprecated]
        total_pnl = sum(s.get("total_pnl_cents", 0) for s in active)
        total_trades = sum(s.get("trade_count", 0) for s in active)
        total_positions = sum(s.get("open_positions", 0) for s in active)
        production_models = [m for m in models if m.get("status") == "production"]

        return {
            "total_pnl_cents": total_pnl,
            "total_pnl_dollars": round(total_pnl / 100, 2),
            "total_trades": total_trades,
            "active_positions": total_positions,
            "paper_versions": len(states),
            "models_total": len(models),
            "models_production": len(production_models),
            "ipc_active": ipc.get("active_files", 0),
            "ipc_stale": ipc.get("stale_files", 0),
            "timestamp": datetime.now(UTC).isoformat(),
        }


# ---------------------------------------------------------------------------
# Metrics helpers
# ---------------------------------------------------------------------------


def _compute_metrics(
    equity_series: list[int | float], initial_equity: int | float
) -> dict[str, float | None]:
    """Compute Sharpe, Sortino, Calmar from equity series (cents)."""
    if len(equity_series) < 2:
        return {
            "sharpe": None,
            "sortino": None,
            "calmar": None,
            "max_drawdown_pct": None,
        }

    # Returns as fractions
    returns: list[float] = []
    for i in range(1, len(equity_series)):
        prev = equity_series[i - 1]
        if prev > 0:
            returns.append((equity_series[i] - prev) / prev)
        else:
            returns.append(0.0)

    if not returns:
        return {
            "sharpe": None,
            "sortino": None,
            "calmar": None,
            "max_drawdown_pct": None,
        }

    mean_r = statistics.mean(returns)
    std_r = statistics.stdev(returns) if len(returns) > 1 else 0.0

    # Sharpe (annualized assuming ~252 periods if daily, but we don't assume)
    sharpe = (mean_r / std_r) if std_r > 0 else None

    # Sortino — downside deviation only
    downside = [r for r in returns if r < 0]
    if downside:
        downside_std = math.sqrt(statistics.mean([r * r for r in downside]))
        sortino = (mean_r / downside_std) if downside_std > 0 else None
    else:
        sortino = float("inf") if mean_r > 0 else None

    # Max drawdown
    peak = equity_series[0] if equity_series[0] > 0 else initial_equity
    max_dd = 0.0
    for eq in equity_series:
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd

    max_dd_pct = round(max_dd * 100, 2)

    # Calmar = mean return / max drawdown
    calmar = (mean_r / max_dd) if max_dd > 0 else None

    return {
        "sharpe": round(sharpe, 3) if sharpe is not None else None,
        "sortino": (
            round(sortino, 3) if sortino is not None and sortino != float("inf") else sortino
        ),
        "calmar": round(calmar, 3) if calmar is not None else None,
        "max_drawdown_pct": max_dd_pct,
    }


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------


def create_app(project_root: Path | None = None) -> Any:
    """Factory — creates the dashboard FastAPI app.

    Returns a FastAPI instance. FastAPI is imported lazily to keep the
    module importable even without the dashboard extra installed.
    """
    from fastapi import FastAPI, Query
    from fastapi.responses import FileResponse, HTMLResponse

    if project_root is None:
        # Infer from package location: src/sibyl/monitoring → 3 levels up
        project_root = Path(__file__).resolve().parents[3]

    reader = DashboardDataReader(project_root)
    static_dir = Path(__file__).resolve().parent / "static"

    app = FastAPI(
        title="Sibyl Ops Dashboard",
        description="Read-only view of Sibyl trading system state",
        version="0.1.0",
    )

    @app.get("/", response_class=HTMLResponse)
    async def index() -> FileResponse:
        return FileResponse(static_dir / "dashboard.html", media_type="text/html")

    @app.get("/api/status")
    async def api_status() -> dict[str, Any]:
        return reader.read_status()

    @app.get("/api/trading")
    async def api_trading() -> list[dict[str, Any]]:
        states = reader.read_paper_states()
        # Cross-reference with model registry for status badges
        models = reader.read_model_registry()
        model_status: dict[str, str] = {}
        for m in models:
            mid = m.get("model_id", "")
            # crypto_v11 → v11
            version_key = mid.split("_", 1)[-1] if "_" in mid else ""
            if version_key:
                model_status[version_key] = m.get("status", "")
        for s in states:
            s["model_status"] = model_status.get(s["version"], "unknown")
        return states

    @app.get("/api/models")
    async def api_models() -> list[dict[str, Any]]:
        return reader.read_model_registry()

    @app.get("/api/ipc")
    async def api_ipc() -> dict[str, Any]:
        return reader.read_ipc_status()

    @app.get("/api/trades")
    async def api_trades(limit: int = Query(200, ge=1, le=1000)) -> list[dict[str, Any]]:
        return reader.read_trade_log(limit=limit)

    @app.get("/api/experiments")
    async def api_experiments(
        limit: int = Query(50, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        return reader.read_experiments(limit=limit)

    @app.get("/api/risk")
    async def api_risk() -> dict[str, Any]:
        return reader.read_risk_state()

    @app.get("/api/research")
    async def api_research() -> dict[str, Any]:
        return reader.read_research()

    @app.get("/api/equities")
    async def api_equities() -> dict[str, Any]:
        return reader.read_equities()

    @app.get("/api/allocation")
    async def api_allocation() -> dict[str, Any]:
        return reader.read_allocation()

    @app.get("/api/execution-quality")
    async def api_execution_quality() -> dict[str, Any]:
        return reader.read_execution_quality()

    return app


# Lazy app factory for `uvicorn sibyl.monitoring.ops_dashboard:_bg_app_factory` (background mode)
# Avoids calling create_app() at import time, which breaks test collection.
def _bg_app_factory():  # noqa: ANN202
    """Uvicorn factory callable — use with ``--factory`` flag."""
    return create_app()
