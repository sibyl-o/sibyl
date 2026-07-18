"""Tests for the R-strategy tournament runner (registration + recording + board)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from sibyl.research.strategy_tournament import StrategyTournament
from sibyl.research.tournament import RoundResult

# scripts/ is not an importable package — load the runner module by path.
_RUNNER = Path(__file__).resolve().parents[3] / "scripts" / "run_r_strategies.py"
_spec = importlib.util.spec_from_file_location("run_r_strategies", _RUNNER)
assert _spec and _spec.loader
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)


def _fake_r_dir(tmp_path: Path) -> str:
    d = tmp_path / "r_strategies"
    d.mkdir()
    (d / "_common.R").write_text("# helper, not a strategy\n")
    (d / "alpha.R").write_text("# strategy\n")
    (d / "beta.R").write_text("# strategy\n")
    return str(d)


def _round(name: str, ic: float, n: int = 100) -> RoundResult:
    return RoundResult(
        challenger_name=name,
        round_at="2026-06-01",
        ic=ic,
        n_observations=n,
        n_tickers=1,
        cohort_label="",
        notes="test",
        pred_std=0.01,
    )


def test_discover_skips_helpers(tmp_path) -> None:
    names = [n for n, _ in runner.discover_strategies(_fake_r_dir(tmp_path))]
    assert names == ["alpha", "beta"]  # _common.R excluded, sorted


def test_run_registers_and_records(tmp_path, monkeypatch) -> None:
    r_dir = _fake_r_dir(tmp_path)
    state = str(tmp_path / "state.json")
    # run() persists the leaderboard to a RELATIVE data/research/ path — chdir
    # into tmp so the test never writes into the real repo's data/.
    monkeypatch.chdir(tmp_path)

    # Stub scorer: alpha scores, beta "fails" (None → no round recorded).
    def fake_scorer(script, *, challenger_name, as_of, out_path, domain, data_dir):
        return _round(challenger_name, ic=0.7) if challenger_name == "alpha" else None

    t = runner.run(
        as_of="2026-06-01",
        r_dir=r_dir,
        data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"),
        state_path=state,
        auto_promote=False,
        scorer=fake_scorer,
    )
    # Both registered (capacity-permitting), but only alpha has a recorded round.
    assert {"alpha", "beta"} <= set(t.state.challengers)
    assert [r["challenger_name"] for r in t.state.rounds] == ["alpha"]
    # The rstrat leaderboard is persisted to its OWN namespaced file (not the
    # bare equities tournament_leaderboard.json) — previously it was computed
    # then discarded.
    board_path = tmp_path / "data/research/tournament_leaderboard_rstrat.json"
    assert board_path.exists()
    assert not (tmp_path / "data/research/tournament_leaderboard.json").exists()
    import json

    rows = json.loads(board_path.read_text())
    # Both registered challengers appear on the board (beta has 0 rounds); alpha
    # (the one with a recorded round) sorts to the top by mean_ic.
    assert rows[0]["challenger_name"] == "alpha"
    assert {r["challenger_name"] for r in rows} == {"alpha", "beta"}


def test_failed_run_records_nothing(tmp_path) -> None:
    r_dir = _fake_r_dir(tmp_path)
    t = StrategyTournament(domain="rstrat", state_path=str(tmp_path / "s.json"))
    rr = runner.score_into_tournament(
        t,
        "alpha",
        str(Path(r_dir) / "alpha.R"),
        as_of="2026-06-01",
        data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"),
        scorer=lambda *a, **k: None,  # run failed
    )
    assert rr is None
    assert t.state.rounds == []  # nothing recorded for a failed run
    assert "alpha" in t.state.challengers  # but it was registered


def test_score_into_tournament_sets_strategy_model_id(tmp_path) -> None:
    r_dir = _fake_r_dir(tmp_path)
    t = StrategyTournament(domain="rstrat", state_path=str(tmp_path / "s.json"))
    rr = runner.score_into_tournament(
        t,
        "alpha",
        str(Path(r_dir) / "alpha.R"),
        as_of="2026-06-01",
        data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"),
        scorer=lambda *a, **k: _round("alpha", ic=0.4),
    )
    assert rr is not None
    assert t.state.challengers["alpha"]["parent_model_id"] == "rstrat_alpha"
