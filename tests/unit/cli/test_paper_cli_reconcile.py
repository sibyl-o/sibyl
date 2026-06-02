"""Tests for `sibyl paper reconcile` — accounting-consistency audit CLI."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from sibyl.cli.paper_cli import paper_app

runner = CliRunner()


def _write_state(data_dir: Path, name: str, state: dict) -> None:
    (data_dir / name).write_text(json.dumps(state))


def _balanced_state() -> dict:
    return {
        "initial_equity_cents": 100_000,
        "cash_cents": 99_400,
        "realized_pnl_cents": 0,
        "positions": {"KXNFL-KC": {"fills_fifo": [[60, 10]]}},
    }


def _unbalanced_state() -> dict:
    s = _balanced_state()
    s["cash_cents"] = 100_400  # +1000 with no realized booking
    return s


def test_reconcile_all_balanced_exits_zero(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    _write_state(data, "paper_crypto_state.json", _balanced_state())
    result = runner.invoke(paper_app, ["reconcile", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["n_unbalanced"] == 0
    assert payload["rows"][0]["balanced"] is True
    assert payload["rows"][0]["residual_cents"] == 0


def test_reconcile_flags_imbalance_exits_nonzero(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    _write_state(data, "paper_crypto_state.json", _balanced_state())
    _write_state(data, "paper_nfl_state.json", _unbalanced_state())
    result = runner.invoke(paper_app, ["reconcile", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["n_unbalanced"] == 1
    nfl = next(r for r in payload["rows"] if r["book"] == "paper_nfl_state.json")
    assert nfl["balanced"] is False
    assert nfl["residual_cents"] == 1_000


def test_reconcile_tolerance_absorbs_small_residual(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    s = _balanced_state()
    s["cash_cents"] = 99_403  # +3c rounding-scale residual
    _write_state(data, "paper_crypto_state.json", s)
    # Default tolerance is 5c → balanced.
    result = runner.invoke(paper_app, ["reconcile", "--json"])
    assert result.exit_code == 0
    # Tighten to 1c → flagged.
    result2 = runner.invoke(paper_app, ["reconcile", "--tolerance", "1", "--json"])
    assert result2.exit_code == 1


def test_reconcile_uncheckable_schema_not_flagged(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    # Alpaca equities snapshot has no fills_fifo → n/a, not a failure.
    _write_state(
        data,
        "paper_equities_state.json",
        {
            "initial_equity_cents": 2_500_000,
            "cash_cents": 100_000,
            "realized_pnl_cents": 0,
            "positions": {"AAPL": {"quantity": 10}},
        },
    )
    result = runner.invoke(paper_app, ["reconcile", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["rows"][0]["checkable"] is False
    assert payload["n_unbalanced"] == 0
