"""`sibyl backtest nfl` and `sibyl calibrate nfl` reach the backtester.

Both commands were added on 2026-02-21 (2bb5182e, b3924c67) importing
`sibyl.domains.nfl.database`, a module that never existed; 5f287d42 (2026-04-11) only moved
them into `cli/backtest_cli.py` and `cli/training.py`. So neither ever ran: each died with
ModuleNotFoundError before touching a database. These tests run the two CLI functions with
the database and the backtester replaced, which proves the import path and the wiring
without a database. They check what the CLI passes on and prints, not how the backtest
grades (`tests/unit/domains/nfl/test_backtest.py` pins that).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sibyl.cli import backtest_cli, training
from sibyl.domains.nfl import backtest as nfl_backtest
from sibyl.domains.nfl import db as nfl_db
from sibyl.monitoring.calibration_audit import CalibrationAuditor

#: What the fake report's summary() returns; the backtest CLI must print it as given.
SUMMARY = "fake-nfl-backtest-summary"

#: Predictions for each season of the fake report, in turn (made up: the tests check
#: wiring, not grades). The two seasons differ, so dropping or repeating one changes the
#: audit.
SEASON_PREDICTIONS = [
    [
        SimpleNamespace(predicted_win_prob=0.6, home_won=True),
        SimpleNamespace(predicted_win_prob=0.3, home_won=False),
    ],
    [
        SimpleNamespace(predicted_win_prob=0.8, home_won=True),
        SimpleNamespace(predicted_win_prob=0.1, home_won=False),
    ],
]


class _FakeReport:
    """The two things the CLIs read from a BacktestReport: summary() and the predictions."""

    def __init__(self, test_seasons: list[int]) -> None:
        self.season_reports = [
            SimpleNamespace(predictions=SEASON_PREDICTIONS[i % len(SEASON_PREDICTIONS)])
            for i, _ in enumerate(test_seasons)
        ]

    def summary(self) -> str:
        return SUMMARY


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

        def run(self, *, train_start: int, test_seasons: list[int]) -> _FakeReport:
            seen["run"] = (train_start, test_seasons)
            return _FakeReport(test_seasons)

    monkeypatch.setattr(nfl_db.NFLDatabaseConfig, "from_env", classmethod(lambda cls: config))
    monkeypatch.setattr(nfl_db, "NFLDatabase", FakeDatabase)
    monkeypatch.setattr(nfl_backtest, "NFLBacktester", FakeBacktester)
    seen["config"] = config
    return seen


def test_backtest_nfl_builds_the_database_from_the_environment(
    wiring: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    backtest_cli._backtest_nfl(train_start=2022, start_year=2023, end_year=2025)
    assert wiring["db_config"] is wiring["config"]
    assert type(wiring["backtester_db"]).__name__ == "FakeDatabase"
    assert wiring["run"] == (2022, [2023, 2024, 2025])
    assert SUMMARY in capsys.readouterr().out


def test_calibrate_nfl_audits_the_backtest_predictions(
    wiring: dict[str, Any], tmp_path: Path
) -> None:
    out = tmp_path / "audit.json"
    training._calibrate_nfl(CalibrationAuditor(), 2024, 2025, 10, str(out))
    assert wiring["db_config"] is wiring["config"]
    assert wiring["run"] == (2022, [2024, 2025])
    audit = json.loads(out.read_text())
    # Every prediction of both seasons reaches the real auditor.
    assert (audit["domain"], audit["n_total"]) == ("nfl", 4)
    # As P(home win) against home_won, each in its own bin: |0.6 - 1|, |0.3 - 0|, |0.8 - 1|
    # and |0.1 - 0| average 0.25. Inverted outcomes or 1 - p give 0.75; auditing one season
    # twice gives 0.35 (the first) or 0.15 (the second).
    assert audit["ece"] == pytest.approx(0.25)
