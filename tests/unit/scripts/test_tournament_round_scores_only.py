"""``tournament_round.py --scores-only`` (G2b RB1): score and record the matrix, nothing else.

``--skip-promote`` alone still drains the research queue, prunes the roster, and archives
a refused run to PG (the G2 review reproduced each). A re-score of a recorded round must
do none of that, because the state file's restore cannot undo it. Driven through the
real ``main()``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from sibyl.models.registry import ModelRegistry
from sibyl.research import tournament as T

from ..research.test_weather_challenger import _register, _round_script, _setup
from ..research.test_weather_venue_fitness import AS_OF
from .test_tournament_round_baseline_refusal import V3, _files, _main, env  # noqa: F401

ARGV = ["--domain", "weather", "--all-active", "--window-days", "7", "--as-of", AS_OF]


def _forbid(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every step a scores-only run must not reach, recorded if it is reached. Recorded,
    not raised: the round wraps the drain and the prune in ``except Exception``, which
    would swallow a raise."""
    mod = _round_script()
    reached: list[str] = []

    def _step(name: str) -> Any:
        def _reached(*_a: Any, **_k: Any) -> Any:
            reached.append(name)
            return {} if name == "drain" else []

        return _reached

    import sibyl.research.weather_r2 as r2

    monkeypatch.setattr(mod, "complete_pending_tickets", _step("drain"))
    monkeypatch.setattr(mod, "maybe_auto_promote", _step("promote"))
    monkeypatch.setattr(T.WeatherTournament, "prune_underperformers", _step("prune"))
    monkeypatch.setattr(r2, "measure_r2", _step("r2"))
    return reached


@pytest.mark.parametrize(
    "extra",
    [
        # Not weather: weather refuses a run without --all-active on its own.
        ["--domain", "crypto", "--as-of", AS_OF, "--scores-only"],
        [*ARGV, "--scores-only", "--register-weather-family", "--models-root", "/tmp/m"],
    ],
    ids=["without-all-active", "with-registration"],
)
def test_scores_only_refuses_what_it_cannot_honour(monkeypatch, env, extra):  # noqa: F811
    with pytest.raises(SystemExit) as exc:
        _main(monkeypatch, extra)
    assert exc.value.code == 2


def test_a_refused_scores_only_run_archives_nothing(tmp_path, monkeypatch, env, capsys):  # noqa: F811
    # No baseline: the weekly run archives a refused family_run tombstone. A scores-only
    # run refuses the same way (rc 1) and writes nothing anywhere.
    reached = _forbid(monkeypatch)
    before = _files(tmp_path)
    assert _main(monkeypatch, [*ARGV, "--scores-only"]) == 1
    assert "[tour-round] REFUSED domain=weather:" in capsys.readouterr().err
    assert env["rows"] == []
    assert _files(tmp_path) == before
    assert reached == []


def _summary(out: str) -> dict[str, Any]:
    """The round's final JSON summary line."""
    line = next(ln for ln in reversed(out.splitlines()) if ln.startswith("{"))
    summary: dict[str, Any] = json.loads(line)
    return summary


def test_scores_only_scores_and_records_the_matrix_and_nothing_else(
    tmp_path,
    monkeypatch,
    capsys,
    env,  # noqa: F811
):
    (tmp_path / V3).parent.mkdir(parents=True)
    registry = ModelRegistry(path=tmp_path / "models" / "registry.json", backend="json")
    wp, t, reg = _setup(tmp_path, monkeypatch, state=V3, registry=registry)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    reached = _forbid(monkeypatch)

    assert _main(monkeypatch, [*ARGV, "--scores-only"]) == 0
    assert reached == []
    assert _summary(capsys.readouterr().out)["scores_only"] is True

    state = T.TournamentState.load(tmp_path / V3)
    at = T._utc_round_at(AS_OF)
    recorded = {r["challenger_name"] for r in state.rounds if T._utc_round_at(r["round_at"]) == at}
    assert {"weather_v2_baseline", spec.name} <= recorded
    assert at in state.family_matrices
    env["queue"].assert_not_called()  # the research queue is never even constructed
    assert env["rows"] == []  # no verdict, no family_run, no refusal archived


def test_skip_promote_alone_still_drains_the_queue(tmp_path, monkeypatch, capsys, env):  # noqa: F811
    # CONTROL: the default behaviour is unchanged; only --scores-only stops the drain, and
    # the summary line names scores_only only when it is set (the weekly unit's is unchanged).
    (tmp_path / V3).parent.mkdir(parents=True)
    registry = ModelRegistry(path=tmp_path / "models" / "registry.json", backend="json")
    wp, t, reg = _setup(tmp_path, monkeypatch, state=V3, registry=registry)
    _register(wp, t, reg, tmp_path, 0.5, 0.5)
    drained: list[Any] = []
    monkeypatch.setattr(
        _round_script(), "complete_pending_tickets", lambda **kw: drained.append(kw) or {}
    )
    assert _main(monkeypatch, [*ARGV, "--skip-promote"]) == 0
    assert len(drained) == 1
    assert "scores_only" not in _summary(capsys.readouterr().out)
    assert sys.modules  # keep the import used
    assert Path(tmp_path / V3).exists()
