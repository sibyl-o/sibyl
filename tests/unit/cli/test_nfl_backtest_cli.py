"""`sibyl backtest nfl` and `sibyl calibrate nfl` reach the backtester.

Both imported `sibyl.domains.nfl.database`, a module that never existed (the import came
with the 2026-04-11 CLI split), so both commands died with ModuleNotFoundError before
touching a database. These tests run the two CLI functions with the database and the
backtester replaced, which proves the import path and the wiring without a database.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sibyl.cli import backtest_cli, training
from sibyl.domains.nfl import backtest as nfl_backtest
from sibyl.domains.nfl import db as nfl_db
from sibyl.domains.nfl.backtest import BacktestReport, GamePrediction
from sibyl.domains.nfl.backtest import NFLBacktester as RealBacktester
from sibyl.monitoring.calibration_audit import CalibrationAuditor
from unit.domains.nfl.test_spread_convention import load_v2_2025


def _v2_report() -> BacktestReport:
    """v2's 285 real 2025 predictions, graded by the real backtester as one season."""
    preds = [
        GamePrediction(
            game_id=r["game_id"],
            season=int(r["season"]),
            week=int(r["week"]),
            home_team=r["home_team"],
            away_team=r["away_team"],
            predicted_spread=float(r["pred_home_spread"]),
            predicted_total=float(r["pred_total"]),
            predicted_win_prob=float(r["pred_home_win_prob"]),
            spread_std=float(r["spread_std"]),
            total_std=float(r["total_std"]),
            home_score=int(r["home_score"]),
            away_score=int(r["away_score"]),
            spread_close=float(r["spread_close"]),
            total_close=float(r["total_close"]),
        )
        for r in load_v2_2025()
    ]
    season = RealBacktester(db=None)._compute_metrics(2025, preds)
    return BacktestReport(season_reports=[season], train_start=2023, min_train_seasons=2)


@pytest.fixture
def wiring(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace the database and the backtester; record what the CLI hands them."""
    seen: dict[str, Any] = {}
    config = object()

    class FakeDatabase:
        def __init__(self, cfg: object) -> None:
            seen["db_config"] = cfg

    class FakeBacktester:
        def __init__(self, db: object) -> None:
            seen["backtester_db"] = db

        def run(self, *, train_start: int, test_seasons: list[int]) -> BacktestReport:
            seen["run"] = (train_start, test_seasons)
            return _v2_report()

    monkeypatch.setattr(nfl_db.NFLDatabaseConfig, "from_env", classmethod(lambda cls: config))
    monkeypatch.setattr(nfl_db, "NFLDatabase", FakeDatabase)
    monkeypatch.setattr(nfl_backtest, "NFLBacktester", FakeBacktester)
    seen["config"] = config
    return seen


def test_backtest_nfl_builds_the_database_from_the_environment(
    wiring: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    backtest_cli._backtest_nfl(train_start=2022, start_year=2025, end_year=2025)
    assert wiring["db_config"] is wiring["config"]
    assert type(wiring["backtester_db"]).__name__ == "FakeDatabase"
    assert wiring["run"] == (2022, [2025])
    assert "ATS=48.9%" in capsys.readouterr().out  # the fixture graded the nflverse way


def test_calibrate_nfl_audits_the_backtest_predictions(
    wiring: dict[str, Any], tmp_path: Path
) -> None:
    out = tmp_path / "audit.json"
    training._calibrate_nfl(CalibrationAuditor(), 2025, 2025, 10, str(out))
    assert wiring["db_config"] is wiring["config"]
    assert wiring["run"] == (2023, [2025])
    audit = json.loads(out.read_text())
    assert (audit["domain"], audit["n_total"]) == ("nfl", 285)
