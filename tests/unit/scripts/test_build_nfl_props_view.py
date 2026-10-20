"""The NFL props view CLI, driven through ``main()`` against a routing fake database."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

SPEC = importlib.util.spec_from_file_location(
    "build_nfl_props_view",
    Path(__file__).resolve().parents[3] / "scripts" / "hunt" / "build_nfl_props_view.py",
)
assert SPEC is not None and SPEC.loader is not None
mod = importlib.util.module_from_spec(SPEC)
sys.modules["build_nfl_props_view"] = mod
SPEC.loader.exec_module(mod)

KICK = datetime(2026, 10, 20, 0, 15, tzinfo=UTC)
GAME = {
    "game_id": "2026_06_WAS_SF",
    "season": 2026,
    "week": 6,
    "game_type": "REG",
    "home_team": "SF",
    "away_team": "WAS",
    "kickoff": KICK,
}


def _snap(observed: datetime, strike: float) -> dict[str, Any]:
    ticker = f"KXNFLPASSYDS-26OCT19WASSF-SFBPURDY13-{int(strike + 0.5)}"
    return {
        "captured_at": observed.replace(minute=0, second=0),
        "observed_at": observed,
        "ticker": ticker,
        "event_ticker": "KXNFLPASSYDS-26OCT19WASSF",
        "series": "KXNFLPASSYDS",
        "player_key": "SFBPURDY13",
        "gsis_id": "00-0036389",
        "game_key": "2026-OCT19-WASSF",
        "floor_strike": strike,
        "yes_bid": 40,
        "yes_ask": 44,
        "yes_bid_size": 7,
        "yes_ask_size": 9,
        "status": "active",
        "source": "live",
    }


ANCHOR = datetime(2026, 10, 19, 22, 7, tzinfo=UTC)
ROWS = [_snap(ANCHOR, 174.5), _snap(ANCHOR, 199.5), _snap(ANCHOR + timedelta(hours=1), 174.5)]


class _Db:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        self.calls.append((query, params))
        if query in (mod.GAMES_SQL, mod.view._KICKOFF_SQL):
            return [GAME]
        if query == mod.SNAPSHOTS_SQL:
            return ROWS
        if query == mod.NON_LIVE_SQL:
            return [{"n": 3}]
        if query == mod.GAME_KEYS_SQL:
            return [{"game_key": "2026-OCT19-WASSF"}, {"game_key": "2026-OCT19-XXXYYY"}]
        if query == mod.RESULTS_SQL:
            return [{"ticker": t, "result": "yes"} for t in params[0]]
        raise AssertionError(f"unrouted query: {query}")


def _run(tmp_path: Path, *extra: str) -> tuple[_Db, dict[str, Any]]:
    db = _Db()
    rc = mod.main(
        [
            "--since",
            "2026-10-15T00:00:00Z",
            "--until",
            "2026-10-22T00:00:00Z",
            "--out-dir",
            str(tmp_path),
            *extra,
        ],
        db=db,
    )
    assert rc == 0
    return db, json.loads((tmp_path / "census.json").read_text())


def test_every_statement_is_a_select():
    for sql in mod.ALL_SQL:
        assert sql.lstrip().upper().startswith("SELECT"), sql


def test_the_view_is_outcome_blind_without_the_flag(tmp_path):
    db, _ = _run(tmp_path)
    assert all(q != mod.RESULTS_SQL for q, _ in db.calls)
    assert not (tmp_path / "outcomes.jsonl").exists()


def test_the_flag_reads_results_for_the_decision_tickers_only(tmp_path):
    db, _ = _run(tmp_path, "--with-outcomes")
    (params,) = [p for q, p in db.calls if q == mod.RESULTS_SQL]
    assert params[0] == sorted({r["ticker"] for r in ROWS})
    lines = (tmp_path / "outcomes.jsonl").read_text().splitlines()
    assert {json.loads(x)["settled_side"] for x in lines} == {"YES"}


def test_each_game_is_read_in_its_bounded_window_under_both_washington_spellings(tmp_path):
    db, _ = _run(tmp_path)
    (params,) = [p for q, p in db.calls if q == mod.SNAPSHOTS_SQL]
    keys, series, lo, hi = params
    assert keys == ["2026-OCT19-WASSF", "2026-OCT19-WSHSF"]
    assert "KXNFLPASSYDS" in series
    assert (lo, hi) == (KICK - timedelta(hours=6), KICK + timedelta(hours=6))


def test_the_non_live_count_reaches_the_census(tmp_path):
    _, census = _run(tmp_path)
    assert census["census"]["non_live_rows"] == 3
    assert census["per_game"][0]["game_id"] == "2026_06_WAS_SF"
    decisions = (tmp_path / "decisions.jsonl").read_text().splitlines()
    assert json.loads(decisions[0])["cluster"] == "2026_06_WAS_SF"


def test_a_game_outside_the_window_is_never_read(tmp_path):
    db = _Db()
    mod.main(["--since", "2026-10-21T00:00:00Z", "--out-dir", str(tmp_path)], db=db)
    assert all(q != mod.SNAPSHOTS_SQL for q, _ in db.calls)


def test_a_game_key_that_does_not_join_is_counted_no_kickoff(tmp_path):
    """Review F2: the per-game reads only fetch keys that join, so the unjoined ones are
    counted from their own SELECT."""
    db, census = _run(tmp_path)
    (params,) = [p for q, p in db.calls if q == mod.GAME_KEYS_SQL]
    assert census["census"]["no_kickoff_game_keys"] == 1
    lo, hi = params[1], params[2]
    assert lo <= KICK - timedelta(hours=6) and hi >= KICK + timedelta(hours=6)


def test_a_stale_outcomes_file_refuses_an_outcome_blind_run(tmp_path):
    """Review F5: an outcome-blind run must not leave an earlier run's outcomes beside its
    fresh decisions. It refuses, and deletes nothing."""
    (tmp_path / "outcomes.jsonl").write_text("{}\n")
    db = _Db()
    rc = mod.main(["--out-dir", str(tmp_path)], db=db)
    assert rc == 2
    assert (tmp_path / "outcomes.jsonl").read_text() == "{}\n"
    assert db.calls == []


def test_a_failed_results_read_writes_no_view_files(tmp_path):
    """Panel r1 F2: with --with-outcomes the results are read before anything is written, so
    a failed read cannot leave fresh decisions beside an earlier run's outcomes."""
    (tmp_path / "outcomes.jsonl").write_text('{"settled_side": "NO", "ticker": "OLD"}\n')

    class _Boom(Exception):
        pass

    class _FailingDb(_Db):
        def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
            if query == mod.RESULTS_SQL:
                self.calls.append((query, params))
                raise _Boom("db timeout")
            return super().fetch_all_dicts(query, params)

    db = _FailingDb()
    with pytest.raises(_Boom):
        mod.main(
            [
                "--since",
                "2026-10-15T00:00:00Z",
                "--until",
                "2026-10-22T00:00:00Z",
                "--out-dir",
                str(tmp_path),
                "--with-outcomes",
            ],
            db=db,
        )
    assert any(q == mod.RESULTS_SQL for q, _ in db.calls)  # it got as far as the results
    assert sorted(p.name for p in tmp_path.iterdir()) == ["outcomes.jsonl"]
    assert "OLD" in (tmp_path / "outcomes.jsonl").read_text()


def test_the_files_load_in_the_hunt_harness(tmp_path):
    """The schema pin against e2's readers (scripts/hunt/run_spec.py, PR #2621). Skipped
    until that script is in the tree, then it fails the moment either side renames a field."""
    run_spec = Path(__file__).resolve().parents[3] / "scripts" / "hunt" / "run_spec.py"
    if not run_spec.exists():
        pytest.skip("scripts/hunt/run_spec.py (the hunt harness, #2621) is not in this tree")
    spec = importlib.util.spec_from_file_location("run_spec_pin", run_spec)
    assert spec is not None and spec.loader is not None
    rs = importlib.util.module_from_spec(spec)
    sys.modules["run_spec_pin"] = rs
    spec.loader.exec_module(rs)
    _run(tmp_path, "--with-outcomes")
    book = rs.load_book(tmp_path / "decisions.jsonl", tmp_path / "snapshots.jsonl")
    outcomes = rs.load_outcomes(tmp_path / "outcomes.jsonl")
    (decision,) = book.decisions
    assert decision.cluster == "2026_06_WAS_SF"
    assert set(decision.tickers) == set(outcomes)
    assert all(
        s.yes_ask_size == 9 and s.yes_bid_size == 7 for v in book.snapshots.values() for s in v
    )
