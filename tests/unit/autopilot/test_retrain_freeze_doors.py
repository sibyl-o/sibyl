"""Every door that trains reads ONE retrain-freeze policy (monday audit S5, panel R1).

R1's finding: the guard was right at its one chokepoint (``run_once``), but the guarantee
is that the incumbent survives intact through look-1, and other doors train. Each test
here drives a door against a freeze BEFORE and AFTER its date, and against a config that
cannot be loaded, with a sentinel for the trainer, plus an unfrozen CONTROL proving the
door does reach the trainer otherwise. The freeze dates are 2099 (frozen) and 2000
(expired), so no test depends on today's date.
"""

from __future__ import annotations

import subprocess
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from sibyl.autopilot import retrain_freeze as rf
from sibyl.autopilot.retrain_loop import AutopilotConfig, RetrainOutcome, run_once
from sibyl.models.registry import ModelRegistry


def _freeze(until: str, domain: str = "weather") -> str:
    return f'[domains.{domain}]\nretrain_frozen_until = {until}\nretrain_frozen_reason = "look-1"\n'


FROZEN = _freeze("2099-01-01")
EXPIRED = _freeze("2000-01-01")
UNFROZEN = "[domains.weather]\ntrain_timeout_seconds = 1800\n"
STATES = pytest.mark.parametrize(
    ("body", "decision"),
    [(FROZEN, "frozen"), (EXPIRED, "freeze_expired")],
    ids=["frozen", "expired"],
)


@pytest.fixture
def freeze_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point the policy at a temporary autopilot config (``None``: a missing file)."""

    def write(body: str | None) -> Path:
        p = tmp_path / "cfg" / "autopilot.toml"
        p.parent.mkdir(exist_ok=True)
        if body is not None:
            p.write_text(body)
        monkeypatch.setattr(rf, "AUTOPILOT_CONFIG", p)
        return p

    return write


@pytest.fixture
def served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """One serving weather book whose pinned model_dir is ``<tmp>/models/weather_v2``;
    the cwd is ``<tmp>``, so the trainer's relative defaults land beside it."""
    model_dir = tmp_path / "models" / "weather_v2"
    book = tmp_path / "paper_weather.toml"
    book.write_text(f'[domains.weather]\nmodel_dir = "{model_dir}"\n')
    monkeypatch.setattr(rf, "SERVING_BOOK_CONFIGS", {"weather": ((book, True),)})
    monkeypatch.chdir(tmp_path)
    return model_dir.resolve()


# ── the policy ──────────────────────────────────────────────────────────────


@STATES
def test_current_freeze_names_the_state(freeze_config, body: str, decision: str) -> None:
    freeze_config(body)
    freeze = rf.current_freeze("weather")
    assert freeze is not None and freeze.decision == decision
    assert "remove BOTH retrain_frozen_until and retrain_frozen_reason" in freeze.message
    assert rf.current_freeze("nfl") is None


def test_control_no_freeze_keys_no_freeze(freeze_config) -> None:
    freeze_config(UNFROZEN)
    assert rf.current_freeze("weather") is None


@pytest.mark.parametrize(
    "body",
    [
        None,
        "this is = = not toml",
        '[domains.weather]\nretrain_freeze_until = 2099-01-01\nretrain_freeze_reason = "x"\n',
        '[defaults]\nretrain_frozen_until = 2099-01-01\nretrain_frozen_reason = "x"\n',
        "[domains.wether]\ntrain_timeout_seconds = 1800\n",
        "[canary]\nmin_shadow_weeks = 1\n",
    ],
    ids=[
        "missing",
        "unparseable",
        "a-misspelled-pair",
        "a-pair-under-defaults",
        "an-unknown-domain",
        "an-unknown-table",
    ],
)
def test_a_config_that_cannot_be_loaded_refuses(freeze_config, body: str | None) -> None:
    """R1 W2/W3: each of these used to read as "no freeze"."""
    freeze_config(body)
    with pytest.raises(rf.FreezeConfigUnavailable):
        rf.current_freeze("weather")


def test_a_pair_under_defaults_is_told_where_it_belongs(tmp_path: Path) -> None:
    p = tmp_path / "ap.toml"
    p.write_text('[defaults]\nretrain_frozen_until = 2099-01-01\nretrain_frozen_reason = "x"\n')
    with pytest.raises(ValueError, match="per-domain"):
        AutopilotConfig.load(p)


def test_the_config_resolves_from_the_repo_root_not_the_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert rf.resolve_config_path("configs/autopilot.toml") == rf.AUTOPILOT_CONFIG
    assert rf.AUTOPILOT_CONFIG == rf.REPO_ROOT / "configs" / "autopilot.toml"
    freeze = rf.current_freeze("weather", now=datetime(2026, 10, 4, 2, 1, tzinfo=UTC))
    assert freeze is not None and freeze.until == date(2026, 11, 30)


def test_the_real_config_loads_as_required_with_every_domain() -> None:
    cfg = AutopilotConfig.load(rf.AUTOPILOT_CONFIG, required=True)
    assert set(cfg.domains) == {"equities", "crypto", "economics", "nfl", "mlb", "nhl", "weather"}


def test_the_served_weather_dir_is_read_from_the_books_configs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The repo's two serving books pin models/weather_v2; the deployed twins the units
    actually run (/etc/sibyl/...) are listed too, read where they exist."""
    entries = rf.SERVING_BOOK_CONFIGS["weather"]
    assert (Path("/etc/sibyl/paper_weather.toml"), False) in entries
    assert (Path("/etc/sibyl/paper_weather_ensemble.toml"), False) in entries
    monkeypatch.setattr(rf, "SERVING_BOOK_CONFIGS", {"weather": tuple(e for e in entries if e[1])})
    assert set(rf.serving_model_dirs("weather")) == {
        (rf.REPO_ROOT / "models" / "weather_v2").resolve()
    }


def test_a_deployed_twin_adds_its_dir_and_a_missing_repo_book_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_book, etc_book = tmp_path / "repo.toml", tmp_path / "etc.toml"
    repo_book.write_text('[domains.weather]\nmodel_dir = "/srv/a"\n')
    etc_book.write_text('[domains.weather]\nmodel_dir = "/srv/b"\n')
    monkeypatch.setattr(
        rf,
        "SERVING_BOOK_CONFIGS",
        {"weather": ((repo_book, True), (etc_book, False), (tmp_path / "gone.toml", False))},
    )
    assert rf.serving_model_dirs("weather") == [Path("/srv/a"), Path("/srv/b")]
    repo_book.unlink()
    with pytest.raises(rf.TrainingRefused, match="missing"):
        rf.serving_model_dirs("weather")


# ── the training boundary ───────────────────────────────────────────────────


@STATES
def test_the_boundary_refuses_the_served_dir_and_allows_research(
    freeze_config, served: Path, tmp_path: Path, body: str, decision: str
) -> None:
    freeze_config(body)
    for target in (served, served / "sub", Path("models/weather_v2")):
        with pytest.raises(rf.TrainingRefused, match=decision.replace("_", " ").split()[0]):
            rf.guard_training_output("weather", target)
    allowed = rf.guard_training_output("weather", tmp_path / "research")
    assert allowed is not None and allowed.decision == decision


def test_control_unfrozen_the_boundary_allows_the_served_dir(freeze_config, served: Path) -> None:
    freeze_config(UNFROZEN)
    assert rf.guard_training_output("weather", served) is None


def test_an_unloadable_config_refuses_even_a_research_train(
    freeze_config, served: Path, tmp_path: Path
) -> None:
    freeze_config(None)
    with pytest.raises(rf.TrainingRefused, match="cannot be loaded"):
        rf.guard_training_output("weather", tmp_path / "research")


@pytest.fixture
def weather_trainers(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Sentinels for both weather trainers and the auto-registration that follows."""
    calls: list[tuple[str, str]] = []

    class _Trainer:
        def __init__(self, output_dir: str) -> None:
            calls.append(("xgboost", output_dir))

        async def train_from_api(self, n_days: int, tune: bool) -> dict:  # noqa: ARG002
            return {}

    async def _bias(n_days: int, output_dir: str) -> dict:  # noqa: ARG001
        calls.append(("bias", output_dir))
        return {"output_path": output_dir}

    monkeypatch.setattr("sibyl.domains.weather.trainer.WeatherModelTrainer", _Trainer)
    monkeypatch.setattr("sibyl.domains.weather.bias_trainer.train_bias", _bias)
    monkeypatch.setattr("sibyl.cli.training._auto_register_model", lambda *a, **k: None)
    return calls


@STATES
def test_sibyl_train_weather_never_writes_the_served_dir_while_frozen(
    freeze_config, served: Path, weather_trainers, tmp_path: Path, body: str, decision: str
) -> None:
    from sibyl.cli.training import _train_weather

    freeze_config(body)
    for output in (None, str(served)):
        with pytest.raises(typer.Exit):
            _train_weather(output=output, xgboost=True)
    assert weather_trainers == []
    research = str(tmp_path / "research")
    _train_weather(output=research, xgboost=True)
    # The bias trainer's default (models/weather_v1) is no serving book's model_dir.
    _train_weather(output=None, xgboost=False)
    assert weather_trainers == [("xgboost", research), ("bias", "models/weather_v1")]


def test_control_unfrozen_sibyl_train_weather_writes_its_default(
    freeze_config, served: Path, weather_trainers
) -> None:
    from sibyl.cli.training import _train_weather

    freeze_config(UNFROZEN)
    _train_weather(output=None, xgboost=True)
    assert weather_trainers == [("xgboost", "models/weather_v2")]


def test_sibyl_train_weather_refuses_when_the_config_cannot_be_loaded(
    freeze_config, served: Path, weather_trainers, tmp_path: Path
) -> None:
    from sibyl.cli.training import _train_weather

    freeze_config(None)
    with pytest.raises(typer.Exit):
        _train_weather(output=str(tmp_path / "research"), xgboost=True)
    assert weather_trainers == []


# ── the supervisor (it trains, then PROMOTES) ───────────────────────────────


def _supervisor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sentinel: list):
    from sibyl.supervisor.config import SupervisorConfig
    from sibyl.supervisor.retrainer import SupervisorRetrainer
    from sibyl.supervisor.state import PendingRefit, SupervisorState

    monkeypatch.chdir(tmp_path)
    state_path = tmp_path / "state.json"
    state = SupervisorState()
    state.add_pending_refit(
        PendingRefit(
            domain="weather",
            reason="low accuracy",
            confidence=0.9,
            accuracy_posterior=0.4,
            n_observations=80,
            queued_at="2026-10-01T00:00:00+00:00",
        )
    )
    state.save(state_path)

    def train(self, cmd):  # noqa: ANN001, ARG001
        sentinel.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="boom")

    monkeypatch.setattr(SupervisorRetrainer, "_run_local_training", train)
    config = SupervisorConfig(state_path=str(state_path), dry_run=False)
    return SupervisorRetrainer(config), state_path


@STATES
def test_the_supervisor_never_dispatches_a_frozen_domain(
    freeze_config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, decision: str
) -> None:
    from sibyl.supervisor.state import SupervisorState

    freeze_config(body)
    calls: list = []
    retrainer, state_path = _supervisor(tmp_path, monkeypatch, calls)
    out = retrainer.process_queue()
    assert out["status"] == decision and calls == []
    assert SupervisorState.load(state_path).refit_history[-1]["status"] == decision
    assert not (tmp_path / "models" / "weather_staged").exists()


def test_the_supervisor_refuses_when_the_config_cannot_be_loaded(
    freeze_config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freeze_config(None)
    calls: list = []
    retrainer, _ = _supervisor(tmp_path, monkeypatch, calls)
    assert retrainer.process_queue()["status"] == "freeze_config_unavailable"
    assert calls == []


def test_control_the_supervisor_dispatches_an_unfrozen_domain(
    freeze_config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freeze_config(UNFROZEN)
    calls: list = []
    retrainer, _ = _supervisor(tmp_path, monkeypatch, calls)
    reg = MagicMock()
    reg.get_production.return_value = None
    with patch("sibyl.models.registry.ModelRegistry", return_value=reg):
        assert retrainer.process_queue()["status"] == "train_failed"
    assert len(calls) == 1 and "weather" in calls[0]


# ── the drift-ticket consumer ───────────────────────────────────────────────


class _Queue:
    def __init__(self, domain: str) -> None:
        self._tickets = [SimpleNamespace(ticket_id=1, payload={"domain": domain})]
        self.in_progress: list = []
        self.completed: list = []
        self.failed: list = []

    def claim_next(self, kinds=None, **_kw):  # noqa: ANN001, ARG002
        return self._tickets.pop(0) if self._tickets else None

    def mark_in_progress(self, ticket_id: int) -> None:
        self.in_progress.append(ticket_id)

    def complete(self, ticket_id: int, outcome: dict, **_kw) -> None:
        self.completed.append((ticket_id, outcome))

    def fail(self, ticket_id: int, msg: str, *, retry: bool = False, **_kw) -> None:
        self.failed.append((ticket_id, msg, retry))

    def release(self, ticket_id: int, *, note: str = "") -> None:
        raise AssertionError("observe mode is not under test")


def _runner(record: list):
    def run(cmd, **_kw):  # noqa: ANN001
        record.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return run


@STATES
def test_a_frozen_drift_ticket_closes_named_never_retrained(
    freeze_config, body: str, decision: str
) -> None:
    from sibyl.research.retrain_consumer import consume_pending_retrains

    freeze_config(body)
    q, record = _Queue("weather"), []
    out = consume_pending_retrains(queue=q, runner=_runner(record))
    assert record == [] and q.in_progress == []
    assert out[0]["status"] == decision
    assert q.completed[0][1]["status"] == decision and "remove BOTH" in q.completed[0][1]["detail"]


def test_a_drift_ticket_is_requeued_when_the_config_cannot_be_loaded(freeze_config) -> None:
    from sibyl.research.retrain_consumer import consume_pending_retrains

    freeze_config(None)
    q, record = _Queue("weather"), []
    out = consume_pending_retrains(queue=q, runner=_runner(record))
    assert record == [] and q.completed == []
    assert out[0]["status"] == "requeued" and q.failed[0][2] is True


def test_control_an_unfrozen_drift_ticket_dispatches(freeze_config) -> None:
    from sibyl.research.retrain_consumer import consume_pending_retrains

    freeze_config(UNFROZEN)
    q, record = _Queue("weather"), []
    out = consume_pending_retrains(queue=q, runner=_runner(record))
    assert record == [["uv", "run", "sibyl", "autopilot", "retrain", "--domain", "weather"]]
    assert out[0]["status"] == "retrained"


# ── run_once: a second frozen domain, trainer AND backtester sentinels ──────


@pytest.mark.parametrize(
    ("now", "decision"),
    [
        (datetime(2026, 10, 4, 2, 1, tzinfo=UTC), "frozen"),
        (datetime(2026, 12, 6, 3, 1, tzinfo=UTC), "freeze_expired"),
    ],
    ids=["before", "after"],
)
def test_two_frozen_domains_never_train_or_backtest_and_a_third_does(
    tmp_path: Path, now: datetime, decision: str
) -> None:
    """The freeze is not weather-only by accident: nfl frozen beside weather."""
    p = tmp_path / "ap.toml"
    p.write_text(_freeze("2026-11-30") + _freeze("2026-11-30", domain="nfl"))
    cfg = AutopilotConfig.load(p, required=True)
    trains: list = []
    backtests: list = []

    def train(cmd, **_kw):  # noqa: ANN001
        trains.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="boom")

    def backtest(*args):  # noqa: ANN002
        backtests.append(args)
        return {}

    registry = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    for domain in ("weather", "nfl"):
        out = run_once(
            domain,
            cfg,
            registry,
            train_runner=train,
            backtest_runner=backtest,
            audit_path=tmp_path / "audit.jsonl",
            now=now,
        )
        assert out.decision == decision, domain
    assert trains == [] and backtests == []
    out = run_once(
        "mlb",
        cfg,
        registry,
        train_runner=train,
        backtest_runner=backtest,
        audit_path=tmp_path / "audit.jsonl",
        now=now,
    )
    assert out.decision == "train_failed" and len(trains) == 1


# ── the CLI: fail closed, and a relative --config from the repo root ────────


def test_the_retrain_cli_refuses_a_config_it_cannot_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sibyl.cli.autopilot_cli import autopilot_app

    called: list = []
    monkeypatch.setattr("sibyl.autopilot.retrain_loop.run_once", lambda *a, **k: called.append(a))
    res = CliRunner().invoke(
        autopilot_app, ["retrain", "--domain", "weather", "--config", str(tmp_path / "gone.toml")]
    )
    assert res.exit_code == 1 and "Refusing to retrain" in res.output
    assert called == []


def test_the_retrain_cli_reads_a_relative_config_from_the_repo_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sibyl.cli.autopilot_cli import autopilot_app

    seen: list[AutopilotConfig] = []

    def fake_run_once(domain, cfg, registry, **_kw):  # noqa: ANN001, ARG001
        seen.append(cfg)
        out = RetrainOutcome(
            domain=domain,
            candidate_model_id=None,
            production_model_id=None,
            timestamp="t",
            dry_run=True,
        )
        out.decision = "frozen"
        return out

    monkeypatch.setattr("sibyl.autopilot.retrain_loop.run_once", fake_run_once)
    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", lambda *a, **k: object())
    monkeypatch.chdir(tmp_path)  # configs/autopilot.toml does not exist here
    res = CliRunner().invoke(
        autopilot_app,
        ["retrain", "--domain", "weather", "--config", "configs/autopilot.toml", "--dry-run"],
    )
    assert res.exit_code == 0, res.output
    assert seen[0].for_domain("weather").retrain_frozen_until == date(2026, 11, 30)
