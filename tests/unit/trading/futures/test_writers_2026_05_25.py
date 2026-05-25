"""Tests for the 2026-05-25 deferred-followup writers.

Covers the two strategy state-file writers that feed the
`/api/portal/futures` dashboard widget:

- `TSMOMStrategy._write_state_snapshot` → `data/tsmom_state.jsonl`
- `EquityIndexBetaHedge._write_state_snapshot` → `data/equity_index_beta_hedge.json`
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

# ────────────────────── TSMOM writer ──────────────────────


@pytest.fixture
def tsmom_strategy(tmp_path: Path):
    """Build a real TSMOMStrategy pointing at a tmp state_dir."""
    from sibyl.trading.futures.tsmom_strategy import TSMOMConfig, TSMOMStrategy

    cfg = TSMOMConfig(
        lookback_observations=10,
        enabled_roots=("ES",),
        state_dir=str(tmp_path),
    )
    return TSMOMStrategy(config=cfg)


def test_tsmom_writes_jsonl_line_with_expected_shape(tsmom_strategy, tmp_path: Path) -> None:
    by_root = {
        "ES": {
            "direction": "long",
            "tsmom_return": 0.012,
            "lookback_observations": 252,
            "front_month": "M26",
            "target_quantity": 2,
            "current_quantity": 0,
            "delta": 2,
        },
    }
    now = datetime(2026, 5, 25, 12, 0, tzinfo=UTC)
    tsmom_strategy._write_state_snapshot(now=now, by_root=by_root)
    path = tmp_path / "tsmom_state.jsonl"
    assert path.is_file()
    lines = path.read_text().strip().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["ts"] == "2026-05-25T12:00:00+00:00"
    assert row["by_root"]["ES"]["direction"] == "long"
    assert row["by_root"]["ES"]["tsmom_return"] == pytest.approx(0.012)


def test_tsmom_appends_to_existing_file(tsmom_strategy, tmp_path: Path) -> None:
    """Multiple cycles append; previous lines are preserved."""
    for i in range(3):
        tsmom_strategy._write_state_snapshot(
            now=datetime(2026, 5, 25, 12, i, tzinfo=UTC),
            by_root={
                "ES": {
                    "direction": "long",
                    "tsmom_return": 0.01 * i,
                    "lookback_observations": 252,
                    "front_month": "M26",
                }
            },
        )
    lines = (tmp_path / "tsmom_state.jsonl").read_text().strip().splitlines()
    assert len(lines) == 3
    # Newest line is last (FuturesPanelReader reads `lines[-1]`).
    last = json.loads(lines[-1])
    assert last["by_root"]["ES"]["tsmom_return"] == pytest.approx(0.02)


def test_tsmom_creates_state_dir_if_missing(tmp_path: Path) -> None:
    from sibyl.trading.futures.tsmom_strategy import TSMOMConfig, TSMOMStrategy

    nested = tmp_path / "deeply" / "nested" / "state"
    cfg = TSMOMConfig(
        enabled_roots=("ES",),
        state_dir=str(nested),
    )
    strat = TSMOMStrategy(config=cfg)
    strat._write_state_snapshot(
        now=datetime.now(UTC),
        by_root={
            "ES": {
                "direction": "flat",
                "tsmom_return": 0.0,
                "lookback_observations": 252,
                "front_month": "M26",
            }
        },
    )
    assert (nested / "tsmom_state.jsonl").is_file()


def test_tsmom_write_failure_does_not_raise(
    tsmom_strategy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disk-full / permission error must not propagate — TSMOM live
    trading must never depend on dashboard observability.
    """

    class _BadPath:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise OSError("simulated disk-full")

    monkeypatch.setattr("sibyl.trading.futures.tsmom_strategy.Path", _BadPath)
    # Should swallow the error.
    tsmom_strategy._write_state_snapshot(
        now=datetime.now(UTC),
        by_root={
            "ES": {
                "direction": "long",
                "tsmom_return": 0.01,
                "lookback_observations": 252,
                "front_month": "M26",
            }
        },
    )


# ────────────────────── Beta-hedge writer ──────────────────────


@pytest.fixture
def beta_hedge_strategy(tmp_path: Path):
    """Build a real EquityIndexBetaHedge pointing at a tmp state_dir."""
    from sibyl.trading.futures.equity_index_beta_hedge import (
        EquityIndexBetaHedge,
        EquityIndexBetaHedgeConfig,
    )

    cfg = EquityIndexBetaHedgeConfig(state_dir=str(tmp_path))
    return EquityIndexBetaHedge(config=cfg)


def test_beta_hedge_writes_json_with_expected_shape(beta_hedge_strategy, tmp_path: Path) -> None:
    beta_hedge_strategy._write_state_snapshot(
        hedge_root="MES",
        front_month="M26",
        dollar_beta_cents=1_250_000_00,
        target_hedge_quantity=-3,
        current_hedge_quantity=-2,
        delta=-1,
    )
    path = tmp_path / "equity_index_beta_hedge.json"
    assert path.is_file()
    blob = json.loads(path.read_text())
    assert blob["hedge_root"] == "MES"
    assert blob["front_month"] == "M26"
    assert blob["dollar_beta_cents"] == 1_250_000_00
    assert blob["target_hedge_quantity"] == -3
    assert blob["current_hedge_quantity"] == -2
    assert blob["delta"] == -1
    assert "computed_at" in blob


def test_beta_hedge_overwrites_on_subsequent_writes(beta_hedge_strategy, tmp_path: Path) -> None:
    """Atomic replace semantics: dashboard always sees the latest."""
    beta_hedge_strategy._write_state_snapshot(
        hedge_root="MES",
        front_month="M26",
        dollar_beta_cents=100_000_00,
        target_hedge_quantity=-1,
        current_hedge_quantity=0,
        delta=-1,
    )
    beta_hedge_strategy._write_state_snapshot(
        hedge_root="MES",
        front_month="U26",
        dollar_beta_cents=200_000_00,
        target_hedge_quantity=-2,
        current_hedge_quantity=-1,
        delta=-1,
    )
    blob = json.loads((tmp_path / "equity_index_beta_hedge.json").read_text())
    # Second write wins.
    assert blob["front_month"] == "U26"
    assert blob["dollar_beta_cents"] == 200_000_00


def test_beta_hedge_no_tmp_leak_after_write(beta_hedge_strategy, tmp_path: Path) -> None:
    """Atomic write uses .json.tmp + os.replace; ensure the tmp file
    doesn't linger after a successful write.
    """
    beta_hedge_strategy._write_state_snapshot(
        hedge_root="MES",
        front_month="M26",
        dollar_beta_cents=0,
        target_hedge_quantity=0,
        current_hedge_quantity=0,
        delta=0,
    )
    artifacts = sorted(p.name for p in tmp_path.iterdir())
    assert artifacts == ["equity_index_beta_hedge.json"]


def test_beta_hedge_write_failure_does_not_raise(
    beta_hedge_strategy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "sibyl.trading.futures.equity_index_beta_hedge.Path",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("disk-full")),
    )
    # Must not raise.
    beta_hedge_strategy._write_state_snapshot(
        hedge_root="MES",
        front_month="M26",
        dollar_beta_cents=0,
        target_hedge_quantity=0,
        current_hedge_quantity=0,
        delta=0,
    )
