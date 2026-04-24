"""Tests for the backtest sweep farm (src/sibyl/backtesting/sweep_runner.py).

These tests exercise the pure coordination logic — enumeration,
dispatch, summary rendering — without touching any real backtester.
Worker adapters are monkey-patched with lightweight callables so the
``ProcessPoolExecutor`` path is actually executed (top-level module
functions are picklable).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sibyl.backtesting import sweep_runner
from sibyl.backtesting.sweep_runner import (
    SweepConfig,
    SweepResult,
    enumerate_grid,
    render_summary,
    run_single,
    run_sweep,
)

# ────────────────────────────────────────────────────────────────────
# Picklable adapter stubs. Defined at module top-level so that the
# ProcessPoolExecutor can serialize them to the worker processes.
# ────────────────────────────────────────────────────────────────────


def _good_adapter(params: dict[str, Any]) -> dict[str, float]:
    """Return synthetic metrics derived from params so each cell differs."""
    delta = float(params.get("target_delta", 0.10))
    return {
        "sharpe": 1.0 + delta,  # monotonic in delta so sort order is stable
        "max_dd": 0.05 + delta,
        "hit_rate": 0.55,
        "total_return_bps": 100.0 * delta,
        "n_trades": 42.0,
    }


def _bad_adapter(_params: dict[str, Any]) -> dict[str, float]:
    raise RuntimeError("intentional test failure")


_TEST_DISPATCH: dict[str, Any] = {
    "put_write": _good_adapter,
    "walk_forward": _bad_adapter,
    # These keys exist so SweepConfig accepts them; we never call them.
    "festina": _good_adapter,
    "multi_domain": _good_adapter,
}


def _install_test_adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    """Swap out the real dispatch table for in-process tests.

    ``run_single``/``run_sweep`` both accept an explicit ``dispatch``
    table — tests prefer that path because monkeypatching module
    globals does NOT propagate into ``ProcessPoolExecutor`` workers.
    We still call this helper so in-process unit tests (without the
    pool) also see the stub adapters.
    """
    monkeypatch.setitem(sweep_runner._DISPATCH, "put_write", _good_adapter)
    monkeypatch.setitem(sweep_runner._DISPATCH, "walk_forward", _bad_adapter)


# ────────────────────────────────────────────────────────────────────
# enumerate_grid
# ────────────────────────────────────────────────────────────────────


def test_enumerate_grid_2x3_yields_six_cells() -> None:
    cells = enumerate_grid({"a": [1, 2], "b": ["x", "y", "z"]})

    assert len(cells) == 6
    # All combinations are present and distinct.
    combos = {(c["a"], c["b"]) for c in cells}
    assert combos == {
        (1, "x"),
        (1, "y"),
        (1, "z"),
        (2, "x"),
        (2, "y"),
        (2, "z"),
    }


def test_enumerate_grid_empty_returns_single_empty_dict() -> None:
    assert enumerate_grid({}) == [{}]


def test_enumerate_grid_with_empty_axis_returns_nothing() -> None:
    assert enumerate_grid({"a": [1, 2], "b": []}) == []


# ────────────────────────────────────────────────────────────────────
# run_single
# ────────────────────────────────────────────────────────────────────


def test_run_single_success_populates_metrics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_test_adapters(monkeypatch)
    cfg = SweepConfig(
        name="cell_a",
        backtester="put_write",
        params={"target_delta": 0.12},
        output_dir=tmp_path,
    )

    result = run_single(cfg)

    assert result.status == "ok"
    assert result.error is None
    assert result.metrics["sharpe"] == pytest.approx(1.12)
    assert result.metrics["total_return_bps"] == pytest.approx(12.0)
    assert result.elapsed_s >= 0.0
    assert result.config is cfg


def test_run_single_failure_returns_failed_status(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_test_adapters(monkeypatch)
    cfg = SweepConfig(
        name="broken_cell",
        backtester="walk_forward",  # mapped to _bad_adapter
        params={},
        output_dir=tmp_path,
    )

    result = run_single(cfg)

    assert result.status == "failed"
    assert result.metrics == {}
    assert result.error is not None
    assert "RuntimeError" in result.error
    assert "intentional test failure" in result.error


def test_run_single_unknown_backtester_is_rejected_at_config_time(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not in"):
        SweepConfig(
            name="bogus",
            backtester="not_a_real_backtester",
            params={},
            output_dir=tmp_path,
        )


# ────────────────────────────────────────────────────────────────────
# run_sweep (end-to-end, in-process-pool)
# ────────────────────────────────────────────────────────────────────


def _configs_for(output_dir: Path, *, n: int) -> list[SweepConfig]:
    deltas = [0.05 + 0.01 * i for i in range(n)]
    return [
        SweepConfig(
            name=f"cell_{i}",
            backtester="put_write",
            params={"target_delta": d},
            output_dir=output_dir,
        )
        for i, d in enumerate(deltas)
    ]


def test_run_sweep_all_succeed_writes_per_run_and_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_test_adapters(monkeypatch)
    configs = _configs_for(tmp_path, n=4)

    results = run_sweep(
        configs,
        workers=2,
        output_dir=tmp_path,
        timeout_s=60.0,
        dispatch=_TEST_DISPATCH,
    )

    assert len(results) == 4
    assert all(r.status == "ok" for r in results)

    # Per-run JSONs exist and round-trip.
    for cfg in configs:
        path = tmp_path / f"{cfg.name}.json"
        assert path.is_file(), f"missing {path}"
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["config"]["name"] == cfg.name
        assert payload["status"] == "ok"
        assert "sharpe" in payload["metrics"]

    # Aggregate summary.jsonl has one line per cell.
    jsonl_lines = (tmp_path / "summary.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(jsonl_lines) == 4
    parsed = [json.loads(line) for line in jsonl_lines]
    names_in_jsonl = {row["config"]["name"] for row in parsed}
    assert names_in_jsonl == {f"cell_{i}" for i in range(4)}

    # Summary.md exists and is sorted by Sharpe descending.
    md = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "# Sweep summary" in md
    # Highest-Sharpe cell (cell_3, delta=0.08 → sharpe=1.08) outranks cell_0.
    idx_top = md.find("cell_3")
    idx_bot = md.find("cell_0")
    assert 0 < idx_top < idx_bot, f"expected cell_3 before cell_0 in:\n{md}"


def test_run_sweep_with_mixed_failures_records_both(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1 broken cell + 3 good cells. The broken one uses the walk_forward
    # key (mapped to _bad_adapter); the others use put_write.
    _install_test_adapters(monkeypatch)
    configs = [
        SweepConfig(
            name="good_0",
            backtester="put_write",
            params={"target_delta": 0.10},
            output_dir=tmp_path,
        ),
        SweepConfig(
            name="bad_1",
            backtester="walk_forward",
            params={},
            output_dir=tmp_path,
        ),
        SweepConfig(
            name="good_2",
            backtester="put_write",
            params={"target_delta": 0.12},
            output_dir=tmp_path,
        ),
        SweepConfig(
            name="good_3",
            backtester="put_write",
            params={"target_delta": 0.15},
            output_dir=tmp_path,
        ),
    ]

    results = run_sweep(
        configs,
        workers=2,
        output_dir=tmp_path,
        timeout_s=60.0,
        dispatch=_TEST_DISPATCH,
    )

    by_name = {r.config.name: r for r in results}
    assert by_name["good_0"].status == "ok"
    assert by_name["good_2"].status == "ok"
    assert by_name["good_3"].status == "ok"
    assert by_name["bad_1"].status == "failed"
    assert "RuntimeError" in (by_name["bad_1"].error or "")

    md = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "ok=3" in md
    assert "failed=1" in md
    # Failures section exists and names the broken cell.
    assert "## Failures" in md
    assert "bad_1" in md.split("## Failures", 1)[1]


# ────────────────────────────────────────────────────────────────────
# render_summary
# ────────────────────────────────────────────────────────────────────


def test_render_summary_empty_returns_header_only() -> None:
    text = render_summary([])
    assert "# Sweep summary" in text
    assert "Total cells: 0" in text
    # Table header is still present even with no data rows.
    assert "| rank | name |" in text


def test_render_summary_sorts_by_sharpe_and_puts_failures_last(tmp_path: Path) -> None:
    cfg_a = SweepConfig(name="alpha", backtester="put_write", params={}, output_dir=tmp_path)
    cfg_b = SweepConfig(name="beta", backtester="put_write", params={}, output_dir=tmp_path)
    cfg_c = SweepConfig(name="gamma", backtester="put_write", params={}, output_dir=tmp_path)
    cfg_z = SweepConfig(name="zulu", backtester="put_write", params={}, output_dir=tmp_path)

    results = [
        SweepResult(
            config=cfg_a,
            metrics={
                "sharpe": 0.8,
                "max_dd": 0.1,
                "hit_rate": 0.5,
                "total_return_bps": 40.0,
                "n_trades": 10,
            },
        ),
        SweepResult(
            config=cfg_b,
            metrics={
                "sharpe": 1.5,
                "max_dd": 0.2,
                "hit_rate": 0.6,
                "total_return_bps": 80.0,
                "n_trades": 15,
            },
        ),
        SweepResult(
            config=cfg_c,
            metrics={
                "sharpe": 1.1,
                "max_dd": 0.05,
                "hit_rate": 0.55,
                "total_return_bps": 50.0,
                "n_trades": 12,
            },
        ),
        SweepResult(config=cfg_z, metrics={}, status="failed", error="Boom: it broke"),
    ]

    text = render_summary(results)

    # Success order: beta (1.5) → gamma (1.1) → alpha (0.8) → zulu (failed).
    idx_beta = text.find("beta")
    idx_gamma = text.find("gamma")
    idx_alpha = text.find("alpha")
    idx_zulu = text.find("zulu")
    assert 0 < idx_beta < idx_gamma < idx_alpha < idx_zulu
    # Failure bullet list picks up the error.
    assert "Boom: it broke" in text


def test_sweep_result_to_dict_roundtrips_through_json(tmp_path: Path) -> None:
    cfg = SweepConfig(name="x", backtester="festina", params={"k": 1}, output_dir=tmp_path)
    r = SweepResult(config=cfg, metrics={"sharpe": 0.3}, elapsed_s=1.5)
    payload = json.loads(json.dumps(r.to_dict()))
    assert payload["config"]["name"] == "x"
    assert payload["config"]["backtester"] == "festina"
    assert payload["metrics"]["sharpe"] == 0.3
    assert payload["status"] == "ok"
