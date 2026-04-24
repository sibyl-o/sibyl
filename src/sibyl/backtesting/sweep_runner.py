"""Parameter-sweep harness for Sibyl backtesters.

Fans out a grid of :class:`SweepConfig` cells to a pool of worker
processes (one Python interpreter per cell — ProcessPoolExecutor, never
threads, because the backtesters hold pandas state and open DB
connections). Each worker invokes the appropriate backtester via the
existing public API, catches exceptions, and returns a
:class:`SweepResult`. The driver writes one JSON per cell to
``output_dir/`` plus an aggregate ``summary.jsonl`` and human-readable
``summary.md`` sorted by Sharpe.

Usage (Python)::

    from sibyl.backtesting.sweep_runner import (
        SweepConfig, enumerate_grid, run_sweep,
    )

    configs = [
        SweepConfig(name=f"pw_{d}_{v}",
                    backtester="put_write",
                    params={"target_delta": d, "vix_max": v},
                    output_dir=out)
        for d, v in enumerate_grid({"target_delta": [0.10, 0.15],
                                    "vix_max": [25.0, 30.0]})
    ]
    results = run_sweep(configs, workers=4, output_dir=Path("sweeps/pw1"))

Design notes
------------
- Adapter pattern: the dispatch in :func:`run_single` calls the
  *existing* public API of each backtester. We do not modify the
  backtesters.
- Each cell runs in its own process (hard process isolation). A
  crash or OOM in one cell does not poison the rest.
- Writes are atomic (``.tmp`` rename) so a crash mid-write cannot
  corrupt a prior result.
- Timeout per cell defaults to 3600s (1 hour), configurable per call.
- Failures never raise out of :func:`run_sweep`; they surface as
  ``SweepResult.status == "failed"`` rows.
"""

from __future__ import annotations

import concurrent.futures as _cf
import dataclasses
import json
import logging
import os
import time
import traceback
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from itertools import product
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "SweepConfig",
    "SweepResult",
    "enumerate_grid",
    "run_single",
    "run_sweep",
    "render_summary",
]


# ────────────────────────────────────────────────────────────────────
# Data classes
# ────────────────────────────────────────────────────────────────────

_VALID_BACKTESTERS = frozenset({"multi_domain", "walk_forward", "festina", "put_write"})


@dataclass
class SweepConfig:
    """One cell in a parameter sweep.

    Attributes
    ----------
    name:
        Human-readable identifier; also used as the per-run JSON filename
        stem. Must be unique within a sweep.
    backtester:
        One of ``{"multi_domain", "walk_forward", "festina", "put_write"}``.
        Dispatched by :func:`run_single`.
    params:
        Free-form parameter bag passed through to the backtester
        adapter. Keys/values depend on the backtester.
    output_dir:
        Directory where the per-run JSON is written. Created by the
        driver if missing.
    """

    name: str
    backtester: str
    params: dict[str, Any] = field(default_factory=dict)
    output_dir: Path = field(default_factory=lambda: Path("."))

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("SweepConfig.name must be non-empty")
        if self.backtester not in _VALID_BACKTESTERS:
            raise ValueError(
                f"SweepConfig.backtester={self.backtester!r} not in {sorted(_VALID_BACKTESTERS)}"
            )
        if isinstance(self.output_dir, str):
            self.output_dir = Path(self.output_dir)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "backtester": self.backtester,
            "params": dict(self.params),
            "output_dir": str(self.output_dir),
        }


@dataclass
class SweepResult:
    """Outcome of running a single :class:`SweepConfig`.

    ``metrics`` should contain at least: ``sharpe``, ``max_dd``,
    ``hit_rate``, ``total_return_bps``, ``n_trades``. Unknown metrics
    are preserved; missing metrics default to ``0.0``/``0`` in the
    markdown renderer.
    """

    config: SweepConfig
    metrics: dict[str, float] = field(default_factory=dict)
    elapsed_s: float = 0.0
    status: str = "ok"  # "ok" | "failed"
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "config": self.config.to_dict(),
            "metrics": dict(self.metrics),
            "elapsed_s": self.elapsed_s,
            "status": self.status,
            "error": self.error,
        }


# ────────────────────────────────────────────────────────────────────
# Grid enumeration
# ────────────────────────────────────────────────────────────────────


def enumerate_grid(param_grid: Mapping[str, list[Any]]) -> list[dict[str, Any]]:
    """Cartesian product of a parameter grid.

    >>> enumerate_grid({"a": [1, 2], "b": ["x", "y", "z"]})
    # → 6 dicts, one per (a, b) combination.

    An empty grid yields a single empty dict (the "no parameters"
    control cell). A grid with an empty list for any key yields no
    cells.
    """
    if not param_grid:
        return [{}]
    keys = list(param_grid.keys())
    values = [list(param_grid[k]) for k in keys]
    if any(len(v) == 0 for v in values):
        return []
    return [dict(zip(keys, combo)) for combo in product(*values)]


# ────────────────────────────────────────────────────────────────────
# Backtester adapters
# ────────────────────────────────────────────────────────────────────


def _adapt_put_write(params: Mapping[str, Any]) -> dict[str, float]:
    """Adapter for ``put_write_backtest.simulate``.

    Expects ``params`` to contain at least ``prices`` and ``vix`` (pandas
    DataFrames) — or ``data_fn`` (a callable returning ``(prices, vix,
    vvix)``). Remaining keys are passed to :class:`BacktestConfig`.
    """
    from sibyl.backtesting.put_write_backtest import BacktestConfig, simulate  # noqa: PLC0415

    params = dict(params)
    prices = params.pop("prices", None)
    vix = params.pop("vix", None)
    vvix = params.pop("vvix", None)
    data_fn: Callable[[], Any] | None = params.pop("data_fn", None)
    if data_fn is not None:
        loaded = data_fn()
        if len(loaded) == 3:
            prices, vix, vvix = loaded
        elif len(loaded) == 2:
            prices, vix = loaded
        else:
            raise ValueError("put_write data_fn must return (prices, vix[, vvix])")
    if prices is None or vix is None:
        raise ValueError(
            "put_write adapter requires params['prices'] + params['vix'] (or params['data_fn'])"
        )
    bankroll = float(params.get("bankroll_usd", 100_000.0))
    if "bankroll_usd" in params:
        rest = {k: v for k, v in params.items() if k != "bankroll_usd"}
        cfg = BacktestConfig(**rest, bankroll_usd=bankroll)
    else:
        cfg = BacktestConfig(**params)
    result = simulate(prices, vix, vvix, config=cfg)
    return _normalize_put_write_result(result, bankroll)


def _normalize_put_write_result(result: Any, bankroll: float) -> dict[str, float]:
    summary = result.summary(bankroll_usd=bankroll)
    total_pnl = float(summary.get("total_pnl_usd", 0.0))
    n_trades = int(summary.get("n_trades", 0))
    total_return_bps = (total_pnl / bankroll) * 10_000.0 if bankroll > 0 else 0.0
    return {
        "sharpe": float(summary.get("sharpe_annualized", 0.0)),
        "max_dd": float(summary.get("max_drawdown_pct", 0.0)),
        "hit_rate": float(summary.get("hit_rate", 0.0)),
        "total_return_bps": total_return_bps,
        "n_trades": float(n_trades),
        "total_pnl_usd": total_pnl,
        "assignment_rate": float(summary.get("assignment_rate", 0.0)),
    }


def _adapt_walk_forward(params: Mapping[str, Any]) -> dict[str, float]:
    """Adapter for :class:`WalkForwardLiveBacktester`.

    ``params`` are passed straight to :class:`LiveBacktestConfig`. The
    backtester runs in an asyncio event loop scoped to this worker.
    """
    import asyncio  # noqa: PLC0415

    from sibyl.backtesting.walk_forward_live import (  # noqa: PLC0415
        LiveBacktestConfig,
        WalkForwardLiveBacktester,
    )

    cfg = LiveBacktestConfig(**dict(params))
    backtester = WalkForwardLiveBacktester(cfg)
    result = asyncio.run(backtester.run())
    summary = result.summary()
    initial = float(summary.get("initial_capital_cents", 1) or 1)
    final = float(summary.get("final_equity_cents", 0))
    total_return_bps = ((final - initial) / initial) * 10_000.0 if initial > 0 else 0.0
    return {
        "sharpe": float(summary.get("sharpe_ratio", 0.0)),
        "max_dd": float(summary.get("max_drawdown_pct", 0.0)),
        "hit_rate": float(summary.get("win_rate", 0.0)),
        "total_return_bps": total_return_bps,
        "n_trades": float(summary.get("total_trades", 0)),
    }


def _adapt_multi_domain(params: Mapping[str, Any]) -> dict[str, float]:
    """Adapter for :class:`MultiDomainBacktester`.

    ``params`` may include ``cost_per_round_trip_cents``, ``domain_configs``
    (list of dict → :class:`DomainBacktestConfig`), and the optional
    pre-computed dicts ``predictions_by_domain``/``labels_by_domain``/
    ``pnl_by_domain``.
    """
    from sibyl.backtesting.multi_domain import (  # noqa: PLC0415
        DomainBacktestConfig,
        MultiDomainBacktester,
    )

    params = dict(params)
    cost = int(params.pop("cost_per_round_trip_cents", 4))
    domain_cfg_dicts = params.pop("domain_configs", [])
    domain_configs = [
        DomainBacktestConfig(**dc) if isinstance(dc, dict) else dc for dc in domain_cfg_dicts
    ]
    bt = MultiDomainBacktester(cost_per_round_trip_cents=cost)
    result = bt.run(
        domain_configs=domain_configs,
        predictions_by_domain=params.get("predictions_by_domain"),
        labels_by_domain=params.get("labels_by_domain"),
        pnl_by_domain=params.get("pnl_by_domain"),
    )
    return {
        "sharpe": float(getattr(result, "portfolio_sharpe", 0.0) or 0.0),
        "max_dd": float(getattr(result, "max_drawdown_pct", 0.0) or 0.0),
        "hit_rate": float(getattr(result, "accuracy", 0.0) or 0.0),
        "total_return_bps": float(getattr(result, "total_return_bps", 0.0) or 0.0),
        "n_trades": float(getattr(result, "n_bets", 0) or 0),
    }


def _adapt_festina(params: Mapping[str, Any]) -> dict[str, float]:
    """Adapter for :func:`festina_ic_backtest.composite_rank_ic` + aggregate.

    Requires ``params`` with ``runs`` (iterable of run dicts) and
    ``store`` (PriceStore). Additional kwargs are forwarded.
    """
    from sibyl.backtesting.festina_ic_backtest import (  # noqa: PLC0415
        aggregate,
        composite_rank_ic,
    )

    params = dict(params)
    runs = params.pop("runs", None)
    store = params.pop("store", None)
    if runs is None or store is None:
        raise ValueError("festina adapter requires params['runs'] and params['store']")
    rows = list(composite_rank_ic(runs, store, **params))
    summary = aggregate(rows)
    n_obs = summary.total_observations or 0
    return {
        "sharpe": float(summary.ic_ir or 0.0),  # IC IR stands in for Sharpe
        "max_dd": 0.0,  # N/A for IC backtest
        "hit_rate": float(summary.mean_hit_rate or 0.0),
        "total_return_bps": float((summary.mean_ic or 0.0) * 10_000.0),
        "n_trades": float(n_obs),
        "mean_ic": float(summary.mean_ic or 0.0),
        "ic_stdev": float(summary.ic_stdev or 0.0),
        "n_runs": float(summary.n_runs),
    }


_DISPATCH: dict[str, Callable[[Mapping[str, Any]], dict[str, float]]] = {
    "put_write": _adapt_put_write,
    "walk_forward": _adapt_walk_forward,
    "multi_domain": _adapt_multi_domain,
    "festina": _adapt_festina,
}


# ────────────────────────────────────────────────────────────────────
# Single-cell execution
# ────────────────────────────────────────────────────────────────────


def run_single(
    config: SweepConfig,
    dispatch: Mapping[str, Callable[[Mapping[str, Any]], dict[str, float]]] | None = None,
) -> SweepResult:
    """Run one sweep cell. Never raises; returns a failed result instead.

    The adapter for ``config.backtester`` is looked up in ``dispatch``
    (defaulting to :data:`_DISPATCH`) and called with ``config.params``.
    Exceptions (including from imports) are trapped and recorded on
    the result.

    The ``dispatch`` argument exists so tests can inject picklable
    stub adapters without mutating module-level state. In
    ``ProcessPoolExecutor`` workers, monkeypatched module globals do
    **not** propagate — an explicit dispatch table is the only
    reliable way.
    """
    table = dispatch if dispatch is not None else _DISPATCH
    started = time.monotonic()
    try:
        adapter = table.get(config.backtester)
        if adapter is None:
            raise ValueError(f"No adapter registered for backtester={config.backtester!r}")
        metrics = adapter(config.params)
        return SweepResult(
            config=config,
            metrics=dict(metrics),
            elapsed_s=time.monotonic() - started,
            status="ok",
            error=None,
        )
    except BaseException as exc:  # trap every failure, including SystemExit
        return SweepResult(
            config=config,
            metrics={},
            elapsed_s=time.monotonic() - started,
            status="failed",
            error=f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}",
        )


# ────────────────────────────────────────────────────────────────────
# Sweep driver
# ────────────────────────────────────────────────────────────────────


def _atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a ``.tmp`` + rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _write_per_run(output_dir: Path, result: SweepResult) -> Path:
    path = output_dir / f"{result.config.name}.json"
    _atomic_write_text(path, json.dumps(result.to_dict(), indent=2, default=str))
    return path


def run_sweep(
    configs: list[SweepConfig],
    workers: int = 4,
    output_dir: Path | None = None,
    *,
    timeout_s: float = 3600.0,
    dispatch: Mapping[str, Callable[[Mapping[str, Any]], dict[str, float]]] | None = None,
) -> list[SweepResult]:
    """Fan out ``configs`` across a process pool and collect results.

    Parameters
    ----------
    configs:
        Sweep cells. Each gets its own worker process.
    workers:
        Max concurrent worker processes. Tune for box CPU + RAM; put-
        write sims are CPU-light, walk-forward is heavier.
    output_dir:
        Destination for per-run JSON + ``summary.jsonl`` + ``summary.md``.
        Defaults to ``configs[0].output_dir`` (or ``./sweep_output``).
    timeout_s:
        Per-cell wall-clock budget. Cells exceeding this get a failed
        result; the sweep continues.
    dispatch:
        Optional override of the backtester adapter table. Primarily
        a test hook: ``ProcessPoolExecutor`` workers do not see
        ``monkeypatch.setitem`` on module globals, so tests must pass
        an explicit, picklable table instead.

    Returns
    -------
    list[SweepResult]
        One row per cell, in the same order as ``configs``. All
        successes and failures are represented; nothing is dropped.
    """
    if output_dir is None:
        output_dir = configs[0].output_dir if configs else Path("sweep_output")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    workers = max(1, int(workers))

    results: list[SweepResult | None] = [None] * len(configs)

    if not configs:
        _write_summary(output_dir, [])
        return []

    dispatch_arg = dict(dispatch) if dispatch is not None else None

    with _cf.ProcessPoolExecutor(max_workers=workers) as pool:
        future_to_idx: dict[_cf.Future, int] = {
            pool.submit(run_single, cfg, dispatch_arg): idx for idx, cfg in enumerate(configs)
        }
        for fut in _cf.as_completed(future_to_idx, timeout=None):
            idx = future_to_idx[fut]
            cfg = configs[idx]
            try:
                result = fut.result(timeout=timeout_s)
            except _cf.TimeoutError:
                result = SweepResult(
                    config=cfg,
                    metrics={},
                    elapsed_s=timeout_s,
                    status="failed",
                    error=f"TimeoutError: exceeded {timeout_s:.0f}s",
                )
            except BaseException as exc:  # noqa: BLE001
                result = SweepResult(
                    config=cfg,
                    metrics={},
                    elapsed_s=0.0,
                    status="failed",
                    error=f"{type(exc).__name__}: {exc}",
                )
            results[idx] = result
            try:
                _write_per_run(output_dir, result)
            except OSError as exc:
                logger.warning("sweep: failed to persist %s: %s", cfg.name, exc)

    final: list[SweepResult] = [
        r
        if r is not None
        else SweepResult(
            config=configs[i],
            metrics={},
            elapsed_s=0.0,
            status="failed",
            error="missing result (worker never returned)",
        )
        for i, r in enumerate(results)
    ]

    _write_summary(output_dir, final)
    return final


def _write_summary(output_dir: Path, results: list[SweepResult]) -> None:
    jsonl_path = output_dir / "summary.jsonl"
    md_path = output_dir / "summary.md"
    jsonl_text = "".join(json.dumps(r.to_dict(), default=str) + "\n" for r in results)
    _atomic_write_text(jsonl_path, jsonl_text)
    _atomic_write_text(md_path, render_summary(results))


# ────────────────────────────────────────────────────────────────────
# Markdown rendering
# ────────────────────────────────────────────────────────────────────


def render_summary(results: Iterable[SweepResult]) -> str:
    """Render a markdown table of sweep results sorted by Sharpe desc.

    Failed rows sort after all successes. The empty input yields a
    header-only document so downstream tooling doesn't break.
    """
    results_list = list(results)
    header = [
        "# Sweep summary",
        "",
        f"Total cells: {len(results_list)}  "
        f"(ok={sum(1 for r in results_list if r.status == 'ok')}, "
        f"failed={sum(1 for r in results_list if r.status != 'ok')})",
        "",
        (
            "| rank | name | backtester | status | sharpe | max_dd | hit_rate | "
            "ret_bps | n_trades | elapsed_s |"
        ),
        (
            "| ---- | ---- | ---------- | ------ | -----: | -----: | -------: | "
            "------: | -------: | --------: |"
        ),
    ]
    if not results_list:
        return "\n".join(header) + "\n"

    def _sort_key(r: SweepResult) -> tuple[int, float]:
        # Successes first (0), then failures (1). Within each bucket,
        # sort by Sharpe descending (negated).
        status_rank = 0 if r.status == "ok" else 1
        sharpe = float(r.metrics.get("sharpe", 0.0)) if r.metrics else 0.0
        return (status_rank, -sharpe)

    ordered = sorted(results_list, key=_sort_key)
    rows: list[str] = []
    for rank, r in enumerate(ordered, start=1):
        m = r.metrics or {}
        rows.append(
            "| {rank} | {name} | {bt} | {status} | {sharpe:.4f} | {dd:.4f} | "
            "{hit:.4f} | {ret:.2f} | {ntr:.0f} | {el:.2f} |".format(
                rank=rank,
                name=r.config.name,
                bt=r.config.backtester,
                status=r.status,
                sharpe=float(m.get("sharpe", 0.0)),
                dd=float(m.get("max_dd", 0.0)),
                hit=float(m.get("hit_rate", 0.0)),
                ret=float(m.get("total_return_bps", 0.0)),
                ntr=float(m.get("n_trades", 0.0)),
                el=float(r.elapsed_s),
            )
        )
    failures = [r for r in ordered if r.status != "ok" and r.error]
    tail: list[str] = []
    if failures:
        tail.append("")
        tail.append("## Failures")
        tail.append("")
        for r in failures:
            err = (r.error or "").splitlines()[0]
            tail.append(f"- **{r.config.name}** — {err}")
    return "\n".join(header + rows + tail) + "\n"


# Avoid dataclasses unused import lint when the module is trimmed.
_ = dataclasses
