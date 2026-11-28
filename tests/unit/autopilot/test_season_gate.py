"""The seasonality gate (operator decision 2026-11-28): no sports retrain or registration
while the domain's games table shows nothing settled in 14 days and nothing scheduled in
7, and none when the table cannot be read (fail closed). Every door is pinned: the gate
itself, the training boundary (``_train_mlb``, ``_train_nhl``, the nfl path of
``train_impl``), the registration boundary (``_auto_register_model``) and ``run_once``,
which records the decision as a freeze is recorded."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from sibyl.autopilot import season_gate as sg
from sibyl.autopilot.retrain_loop import AutopilotConfig, run_once
from sibyl.models.registry import ModelRegistry

NOW = datetime(2026, 11, 28, 15, 0, tzinfo=UTC)


class _Db:
    """A read-only double: records the query and answers one row."""

    def __init__(self, row=None, exc: Exception | None = None) -> None:
        self.row, self.exc, self.calls = row, exc, []

    def fetch_one_dict(self, sql, params=None):  # noqa: ANN001
        self.calls.append((sql, params))
        if self.exc is not None:
            raise self.exc
        return self.row


def _decision(domain: str, settled: int | None, scheduled: int | None, error=None):
    return sg.SeasonDecision(domain, settled, scheduled, "s", "u", error=error)


# ── the gate ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("domain", ["crypto", "equities", "economics", "weather"])
def test_a_domain_with_no_season_is_never_gated_and_never_reads(domain: str) -> None:
    db = _Db(exc=AssertionError("read"))
    assert sg.season_decision(domain, NOW, db=db) is None
    assert sg.guard_in_season(domain, NOW, db=db) is None
    assert db.calls == []


@pytest.mark.parametrize(
    ("settled", "scheduled", "refused"),
    [(3, 0, False), (0, 5, False), (12, 40, False), (0, 0, True)],
    ids=["settled-only", "scheduled-only", "both", "neither"],
)
@pytest.mark.parametrize("domain", sg.SEASONAL_DOMAINS)
def test_both_zero_refuses_and_either_one_passes(domain, settled, scheduled, refused) -> None:
    out = sg.season_decision(domain, NOW, db=_Db({"settled": settled, "scheduled": scheduled}))
    assert out is not None
    assert (out.settled, out.scheduled, out.error) == (settled, scheduled, None)
    assert out.refused is refused
    assert out.decision == ("out_of_season" if refused else "in_season")


@pytest.mark.parametrize(
    "db",
    [_Db(exc=RuntimeError("relation mlb_games does not exist")), _Db(row=None)],
    ids=["query-fails", "no-row"],
)
def test_an_unreadable_schedule_refuses(db: _Db) -> None:
    """Fail closed: the opposite of capture_nfl_prop_ladders._in_season."""
    out = sg.season_decision("mlb", NOW, db=db)
    assert out is not None and out.refused and out.settled is None and out.scheduled is None
    assert out.error and "fail closed" in out.message


def test_no_database_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom():
        raise OSError("connection refused")

    monkeypatch.setattr("sibyl.db.get_db", boom)
    out = sg.season_decision("nhl", NOW)
    assert out is not None and out.refused and "connection refused" in (out.error or "")


def test_the_windows_are_14_days_back_and_7_ahead_on_the_tables_own_column() -> None:
    db = _Db({"settled": 1, "scheduled": 0})
    sg.season_decision("mlb", NOW, db=db)
    sql, params = db.calls[0]
    assert "FROM mlb_games" in sql and "game_date" in sql and "'Cancelled'" in sql
    today = date(2026, 11, 28)
    assert params == (
        date(2026, 11, 14),
        today,
        today,
        date(2026, 12, 5),
        date(2026, 11, 14),
        date(2026, 12, 5),
    )
    db = _Db({"settled": 1, "scheduled": 0})
    sg.season_decision("nfl", NOW, db=db)
    sql, params = db.calls[0]
    assert "FROM games" in sql and "kickoff" in sql
    assert params[0] == datetime(2026, 11, 14, 15, 0, tzinfo=UTC)
    assert params[1] == NOW and params[3] == datetime(2026, 12, 5, 15, 0, tzinfo=UTC)
    db = _Db({"settled": 1, "scheduled": 0})
    sg.season_decision("nhl", NOW, db=db)
    assert "FROM nhl_games" in db.calls[0][0]


def test_guard_raises_with_the_decision() -> None:
    with pytest.raises(sg.OutOfSeason, match="out of season") as info:
        sg.guard_in_season("mlb", NOW, db=_Db({"settled": 0, "scheduled": 0}))
    assert info.value.decision.decision == "out_of_season"


# ── the training and registration boundaries ──────────────────────────────────


@pytest.fixture
def out_of_season(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    asked: list[str] = []

    def decide(domain, now=None, *, db=None):  # noqa: ANN001, ARG001
        asked.append(domain)
        return _decision(domain, 0, 0) if domain in sg.SEASONAL_DOMAINS else None

    monkeypatch.setattr(sg, "season_decision", decide)
    return asked


@pytest.mark.parametrize(
    ("trainer", "db_path"),
    [("_train_mlb", "sibyl.domains.mlb.db.MLBDatabase"),
     ("_train_nhl", "sibyl.domains.nhl.db.NHLDatabase")],
)  # fmt: skip
def test_the_sports_trainers_refuse_before_any_data_is_read(
    out_of_season, monkeypatch: pytest.MonkeyPatch, trainer: str, db_path: str
) -> None:
    from sibyl.cli import training as t

    opened: list = []
    monkeypatch.setattr(db_path, lambda *a, **k: opened.append(a))
    with pytest.raises(typer.Exit) as info:
        getattr(t, trainer)()
    assert info.value.exit_code == sg.EXIT_OUT_OF_SEASON == 75  # a skip, not a fault
    assert opened == [] and out_of_season == [trainer.removeprefix("_train_")]


def test_the_nfl_path_of_train_impl_refuses_before_any_data_is_read(
    out_of_season, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sibyl.cli import app
    from sibyl.cli import training as t

    opened: list = []
    monkeypatch.setattr(t, "_resolve_max_completed_season", lambda _d: 2025)
    monkeypatch.setattr("sibyl.domains.nfl.db.NFLDatabase", lambda *a, **k: opened.append(a))
    res = CliRunner().invoke(app, ["train", "nfl"])
    assert res.exit_code == sg.EXIT_OUT_OF_SEASON, res.output
    assert "out of season" in res.output
    assert opened == [] and out_of_season == ["nfl"]


def test_an_unreadable_schedule_exits_1_never_the_skip_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A DB outage is a fault and must page: exit 1, which no unit declares as success."""
    from sibyl.cli import training as t

    monkeypatch.setattr(
        sg, "season_decision", lambda d, now=None, *, db=None: _decision(d, None, None, "OSError")
    )
    monkeypatch.setattr("sibyl.domains.mlb.db.MLBDatabase", lambda *a, **k: pytest.fail("read"))
    with pytest.raises(typer.Exit) as info:
        t._train_mlb()
    assert info.value.exit_code == 1


def test_the_bayesian_door_refuses_before_r_runs(
    out_of_season, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sibyl train bayesian` for a sports domain: refused before the R/Stan subprocess."""
    from sibyl.cli import training as t

    monkeypatch.setattr("subprocess.run", lambda *a, **k: pytest.fail("R/Stan ran out of season"))
    with pytest.raises(typer.Exit) as info:
        t._train_bayesian("nhl", test_mode=True)
    assert info.value.exit_code == sg.EXIT_OUT_OF_SEASON and out_of_season == ["nhl"]


REPO = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("unit", ["sibyl-train.service", "sibyl-retrain-nfl.service"])
def test_every_scheduled_unit_that_reaches_the_gate_declares_the_skip_a_success(unit: str):
    """Off season (about 27 weeks a year for nfl) the gate exits 75; a unit without this
    line would read failed every week, and page. 1 stays a failure."""
    lines = (REPO / "deploy" / "systemd" / unit).read_text().splitlines()
    assert [ln for ln in lines if ln.startswith("SuccessExitStatus=")] == [
        f"SuccessExitStatus=0 {sg.EXIT_OUT_OF_SEASON}"
    ]


def test_no_other_unit_reaches_the_gate_undeclared():
    """Every deploy unit that trains a seasonal domain (``sibyl train mlb|nhl|nfl`` or the
    weekly sports script) declares the skip code."""
    import re

    reaches = re.compile(r"sibyl train (mlb|nhl|nfl)\b|retrain_sports_weekly\.sh")
    for path in sorted((REPO / "deploy").rglob("sibyl-*.service")):
        text = path.read_text()
        starts = [ln for ln in text.splitlines() if ln.startswith("ExecStart=")]
        if any(reaches.search(ln) for ln in starts):
            assert f"SuccessExitStatus=0 {sg.EXIT_OUT_OF_SEASON}" in text, path.name


def test_registration_refuses_out_of_season_and_writes_nothing(
    out_of_season, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sibyl.cli import training as t

    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    model = tmp_path / "models" / "sibyl_autopilot_mlb_1"
    model.mkdir(parents=True)
    (model / "metadata.json").write_text(json.dumps({"metrics": {}}))
    with pytest.raises(typer.Exit) as info:
        t._auto_register_model(str(model), "mlb", {})
    assert info.value.exit_code == sg.EXIT_OUT_OF_SEASON
    assert not (tmp_path / "models" / "registry.json").exists()


def test_registration_files_the_row_under_the_trainers_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mislabel fix at the registration boundary: a metadata.json naming no domain in
    a dir starting with none (the autopilot's) is registered under the caller's domain."""
    from sibyl.cli import training as t

    monkeypatch.setattr(sg, "season_decision", lambda d, now=None, *, db=None: None)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    model = tmp_path / "models" / "some_candidate_7"
    model.mkdir(parents=True)
    (model / "metadata.json").write_text(json.dumps({"metrics": {"win_accuracy": 0.6}}))
    t._auto_register_model(str(model), "nhl", {})
    entry = ModelRegistry(path=tmp_path / "models" / "registry.json", backend="json").get(
        "some_candidate_7"
    )
    assert entry is not None and (entry.domain, entry.status) == ("nhl", "experimental")


def test_a_domain_with_no_season_registers_without_reading_a_schedule(
    out_of_season, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sibyl.cli import training as t

    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    model = tmp_path / "models" / "crypto_v99"
    model.mkdir(parents=True)
    (model / "metrics.json").write_text(json.dumps({"accuracy": 0.5}))
    t._auto_register_model(str(model), "crypto", {})
    assert out_of_season == ["crypto"]  # asked; answered None; never refused
    reg = ModelRegistry(path=tmp_path / "models" / "registry.json", backend="json")
    assert reg.get("crypto_v99") is not None


# ── run_once records the decision ─────────────────────────────────────────────


def test_run_once_records_out_of_season_and_trains_nothing(tmp_path: Path) -> None:
    trains: list = []

    def train(cmd, **_kw):  # noqa: ANN001
        trains.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="")

    audit = tmp_path / "audit.jsonl"
    out = run_once(
        "mlb",
        AutopilotConfig(audit_path=str(audit)),
        ModelRegistry(path=tmp_path / "registry.json", backend="json"),
        train_runner=train,
        backtest_runner=lambda *_: pytest.fail("backtested out of season"),
        audit_path=audit,
        now=NOW,
        season_check=lambda d, _now: _decision(d, 0, 0),
    )
    assert out.decision == "out_of_season" and "out of season" in out.reason
    assert trains == []
    (row,) = [json.loads(line) for line in audit.read_text().splitlines()]
    assert (row["event"], row["domain"], row["decision"]) == (
        "autopilot_retrain",
        "mlb",
        "out_of_season",
    )


def test_run_once_uses_the_real_gate_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No season_check: run_once asks season_gate (patched at retrain_loop's import)."""
    asked: list[str] = []

    def decide(domain, now):  # noqa: ANN001, ARG001
        asked.append(domain)
        return _decision(domain, None, None, error="OSError: down")

    monkeypatch.setattr("sibyl.autopilot.retrain_loop.season_decision", decide)
    out = run_once(
        "nfl",
        AutopilotConfig(audit_path=str(tmp_path / "a.jsonl")),
        ModelRegistry(path=tmp_path / "registry.json", backend="json"),
        train_runner=lambda *a, **k: pytest.fail("trained on an unreadable schedule"),
        audit_path=tmp_path / "a.jsonl",
        now=NOW,
    )
    assert asked == ["nfl"] and out.decision == "out_of_season" and "fail closed" in out.reason
