"""`sibyl train equities --window-purge` reaches the trainer's config (#2143).

The window-level purge (split ``window_purge_v1``) is a config flag that defaults OFF.
Same contract as the #2559 run pins: the flag is applied after every preset branch, and
WITHOUT it the config is the one the CLI always built (the weekly recipe does not move).
"""

from __future__ import annotations

import dataclasses

import pytest
from typer.testing import CliRunner

# The weekly retrain's exact train flags (scripts/retrain_equities_weekly.sh, #2539).
WEEKLY_FLAGS = [
    "--val-season",
    "2026",
    "--ranker",
    "lambdarank",
    "--horizon",
    "252",
    "--boruta",
    "--val-years",
    "3",
]


class _Stop(Exception):
    pass


def _capture(monkeypatch, argv: list[str]) -> tuple[dict, str]:
    import sibyl.domains.equities.trainer as tr
    from sibyl.cli import app

    seen: dict = {}

    class _FakeTrainer:
        def __init__(self, config) -> None:
            seen["config"] = dataclasses.asdict(config)
            raise _Stop

    monkeypatch.setattr(tr, "EquitiesModelTrainer", _FakeTrainer)
    result = CliRunner().invoke(app, argv)
    assert isinstance(result.exception, _Stop), result.output
    return seen["config"], result.output


@pytest.mark.parametrize("preset", ["", "v8", "value"])
@pytest.mark.parametrize(("argv", "expected"), [(["--window-purge"], True), ([], False)])
def test_window_purge_reaches_the_trainer_config(monkeypatch, preset, argv, expected) -> None:
    args = ["train", "equities", "--horizon", "252", *argv]
    if preset:
        args += ["--preset", preset]
    got, output = _capture(monkeypatch, args)
    assert got["window_purge"] is expected
    # The header names the split only when the flag is given.
    assert ("window_purge_v1" in output) is expected


class _Reached(Exception):
    pass


@pytest.mark.parametrize(
    "domain", ["crypto", "mlb", "nhl", "weather", "nfl", "economics", "bayesian"]
)
def test_window_purge_is_refused_outside_equities(monkeypatch, domain) -> None:
    """Only the equities trainer has a window purge. Elsewhere the flag would be accepted
    and silently ignored, so the command refuses before any trainer runs."""
    import sibyl.cli.training as training
    import sibyl.domains.nfl.db as nfl_db
    from sibyl.cli import app

    def reached(*_a, **_k):
        raise _Reached(domain)

    for name in (
        "_train_crypto",
        "_train_mlb",
        "_train_nhl",
        "_train_weather",
        "_train_bayesian",
        "_train_all_bayesian",
        "_resolve_max_completed_season",
    ):
        monkeypatch.setattr(training, name, reached)
    monkeypatch.setattr(nfl_db, "NFLDatabase", reached)

    result = CliRunner().invoke(app, ["train", domain, "--window-purge"])
    assert not isinstance(result.exception, _Reached), result.output
    assert result.exit_code == 1, result.output
    assert "--window-purge is equities-only" in result.output


def test_the_flag_changes_only_its_own_field(monkeypatch, tmp_path) -> None:
    out = str(tmp_path / "wp")
    base, _ = _capture(monkeypatch, ["train", "equities", "--output", out, *WEEKLY_FLAGS])
    flagged, _ = _capture(
        monkeypatch, ["train", "equities", "--output", out, *WEEKLY_FLAGS, "--window-purge"]
    )
    assert base["window_purge"] is False
    assert {k for k in base if base[k] != flagged[k]} == {"window_purge"}
