"""Tests for the R-strategy tournament runner (registration + recording + board)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from sibyl.research.strategy_tournament import StrategyTournament
from sibyl.research.tournament import ChallengerSpec, RoundResult

# scripts/ is not an importable package — load the runner module by path.
_RUNNER = Path(__file__).resolve().parents[3] / "scripts" / "run_r_strategies.py"
_spec = importlib.util.spec_from_file_location("run_r_strategies", _RUNNER)
assert _spec and _spec.loader
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)


@pytest.fixture(autouse=True)
def _no_ambient_db(monkeypatch):
    """No test in this file may reach the real Postgres pool.

    THIS FILE IS THE ONE THAT POLLUTED PRODUCTION: on 2026-07-30, 23
    fabricated `strategy_trials` rows (`alpha`, `beta`, `strat_00`..`strat_13`,
    `aaa`/`bbb`/`ccc`, `flaky`, `heavy`, `listed_strat`, `unlisted_strat`) were
    found on gmk, inflating the rstrat DSR multiple-testing floor from 40 real
    trials to 63 — a 58% inflated penalty on a PRE-REGISTERED input to the
    2026-08-19 decision look.

    Two sibling tests here already patched `_get_db`; the other eight did not,
    and that was the whole gap. Autouse closes it for every test in the file,
    now and in future. A test that wants a db still injects its own (its
    monkeypatch runs after this fixture and wins).
    """
    monkeypatch.setattr(
        runner, "_get_db", lambda: (_ for _ in ()).throw(RuntimeError("no db (unit test)"))
    )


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
    def fake_scorer(script, *, challenger_name, as_of, out_path, domain, data_dir, **_kw):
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


def test_run_registers_more_than_default_cap(tmp_path, monkeypatch) -> None:
    """Regression (gmk 2026-07-21): 26 discovered strategies vs the class default
    max_active=10 — the 11th register_challenger raised ValueError and crashed
    the weekly scoring loop. run() must size the roster cap to the discovered
    suite so every strategy registers and scores."""
    d = tmp_path / "r_strategies"
    d.mkdir()
    names = [f"strat_{i:02d}" for i in range(14)]  # > default cap of 10
    for nm in names:
        (d / f"{nm}.R").write_text("# strategy\n")
    monkeypatch.chdir(tmp_path)

    def fake_scorer(script, *, challenger_name, as_of, out_path, domain, data_dir, **_kw):
        return _round(challenger_name, ic=0.5)

    t = runner.run(
        as_of="2026-06-01",
        r_dir=str(d),
        data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"),
        state_path=str(tmp_path / "state.json"),
        auto_promote=False,
        scorer=fake_scorer,
    )
    assert set(names) <= set(t.state.challengers)  # all 14 registered, no cap crash
    assert len(t.state.rounds) == len(names)  # and every one scored a round


def test_run_resumes_state_registered_at_old_cap(tmp_path, monkeypatch) -> None:
    """The exact production incident shape: a state file already holding
    challengers registered under the old cap-10 run, resumed by a run that
    discovers MORE strategies. Already-registered names must be skipped (no
    duplicate registration), the new ones must register past the old cap, and
    every strategy scores a round."""
    d = tmp_path / "r_strategies"
    d.mkdir()
    names = [f"strat_{i:02d}" for i in range(14)]
    for nm in names:
        (d / f"{nm}.R").write_text("# strategy\n")
    monkeypatch.chdir(tmp_path)
    state = str(tmp_path / "state.json")

    # Pre-populate the state with the first 10 (as the crashed cap-10 run left it).
    pre = StrategyTournament(domain="rstrat", state_path=state, max_active=10)
    for nm in names[:10]:
        pre.register_challenger(ChallengerSpec(name=nm, parent_model_id=f"rstrat_{nm}"))

    def fake_scorer(script, *, challenger_name, as_of, out_path, domain, data_dir, **_kw):
        return _round(challenger_name, ic=0.5)

    t = runner.run(
        as_of="2026-06-01",
        r_dir=str(d),
        data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"),
        state_path=state,
        auto_promote=False,
        scorer=fake_scorer,
    )
    assert set(names) <= set(t.state.challengers)  # 10 resumed + 4 new, no crash
    assert len(t.state.rounds) == len(names)  # every strategy scored exactly once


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


def test_score_into_tournament_registers_empty_parent_lineage(tmp_path) -> None:
    """R sleeves have NO parent/incumbent model (wave-2 P0 B2): the old
    parent_model_id=rstrat_<name> equalled the promotion target once
    model_id_for prefixes it, tripping the incumbent self-promotion refusal
    in auto_promote_eligible. score_into_tournament now registers with an
    empty lineage regardless of the (now lineage-unused) model_id arg."""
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
    assert t.state.challengers["alpha"]["parent_model_id"] == ""


def test_reconcile_deactivates_ghost_challengers(tmp_path):
    from sibyl.research.strategy_tournament import StrategyTournament
    from sibyl.research.tournament import ChallengerSpec

    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="alive", parent_model_id=""))
    t.register_challenger(ChallengerSpec(name="deleted_sleeve", parent_model_id=""))
    runner._reconcile_state(t, discovered={"alive"})
    assert t.state.challengers["alive"]["active"] is True
    assert t.state.challengers["deleted_sleeve"]["active"] is False


def test_reconcile_clears_bogus_parent_lineage(tmp_path):
    from sibyl.research.strategy_tournament import StrategyTournament
    from sibyl.research.tournament import ChallengerSpec

    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    # The wave-1 registration shape: parent_model_id == rstrat_<name>.
    t.register_challenger(
        ChallengerSpec(name="kalman_trend", parent_model_id="rstrat_kalman_trend")
    )
    runner._reconcile_state(t, discovered={"kalman_trend"})
    assert t.state.challengers["kalman_trend"]["parent_model_id"] == ""


def test_reconcile_is_idempotent(tmp_path):
    from sibyl.research.strategy_tournament import StrategyTournament
    from sibyl.research.tournament import ChallengerSpec

    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="a", parent_model_id=""))
    runner._reconcile_state(t, discovered={"a"})
    before = dict(t.state.challengers)
    runner._reconcile_state(t, discovered={"a"})
    assert t.state.challengers == before


def test_run_seeds_trials_and_floors_n_trials(tmp_path, monkeypatch):
    """run() must (fail-soft) seed strategy_trials for each discovered sleeve
    and pass the domain ever-tried count as the tournament's n_trials_floor."""
    monkeypatch.chdir(tmp_path)

    calls = {"seeded": [], "floor": None}

    class FakeDB:
        pass

    def fake_get_db():
        return FakeDB()

    def fake_seed(db, *, strategy, domain):
        calls["seeded"].append((strategy, domain))
        return True

    def fake_count(db, domain):
        return 31

    monkeypatch.setattr(runner, "_get_db", fake_get_db)
    monkeypatch.setattr("sibyl.research.strategy_trials.register_seed_trial", fake_seed)
    monkeypatch.setattr("sibyl.research.strategy_trials.domain_n_trials", fake_count)
    r_dir = tmp_path / "r"
    r_dir.mkdir()
    (r_dir / "alpha.R").write_text("# stub")
    t = runner.run(
        as_of="2026-07-23",
        r_dir=str(r_dir),
        data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"),
        state_path=str(tmp_path / "state.json"),
        auto_promote=False,
        scorer=lambda *a, **k: None,
    )
    assert ("alpha", "rstrat") in calls["seeded"]
    assert t.n_trials_floor == 31


def test_run_without_db_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(runner, "_get_db", lambda: (_ for _ in ()).throw(RuntimeError("no db")))
    r_dir = tmp_path / "r"
    r_dir.mkdir()
    (r_dir / "alpha.R").write_text("# stub")
    t = runner.run(
        as_of="2026-07-23",
        r_dir=str(r_dir),
        data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"),
        state_path=str(tmp_path / "state.json"),
        auto_promote=False,
        scorer=lambda *a, **k: None,
    )
    assert t.n_trials_floor == 0


def test_run_passes_roster_cost_and_weights_params_to_scorer(tmp_path, monkeypatch):
    """wave-2 P0 T8: run() must load r_strategies/roster.toml and thread each
    sleeve's cost_bps/assumed_daily_turnover/timeout_s/weights_out through
    score_into_tournament -> scorer. A LISTED sleeve gets its declared row; an
    UNLISTED sleeve (no roster.toml entry) still gets the pre-registered
    RosterRow defaults (fail-open, per rstrat_roster's own contract) rather
    than the old hardcoded-zero/None behavior."""
    # run() persists the leaderboard to a RELATIVE data/research/ path — chdir
    # into tmp so the test never writes into the real repo's data/.
    monkeypatch.chdir(tmp_path)
    r_dir = tmp_path / "r_strategies"
    r_dir.mkdir()
    (r_dir / "listed_strat.R").write_text("# stub\n")
    (r_dir / "unlisted_strat.R").write_text("# stub\n")
    (r_dir / "roster.toml").write_text(
        "[listed_strat]\n"
        'kind = "strategy"\n'
        "timeout_s = 120\n"
        "cost_bps = 12.5\n"
        "assumed_daily_turnover = 0.4\n"
        "weights = true\n"
    )
    out_dir = tmp_path / "out"

    captured: dict[str, dict] = {}

    def spy_scorer(script, *, challenger_name, as_of, out_path, domain, data_dir, **kw):
        captured[challenger_name] = kw
        return _round(challenger_name, ic=0.5)

    runner.run(
        as_of="2026-07-23",
        r_dir=str(r_dir),
        data_dir=str(tmp_path),
        out_dir=str(out_dir),
        state_path=str(tmp_path / "state.json"),
        auto_promote=False,
        scorer=spy_scorer,
    )

    listed = captured["listed_strat"]
    assert listed["cost_bps"] == 12.5
    assert listed["assumed_daily_turnover"] == 0.4
    assert listed["timeout_s"] == 120
    assert listed["weights_out"] == str(out_dir / "weights" / "listed_strat.jsonl")

    unlisted = captured["unlisted_strat"]
    assert unlisted["cost_bps"] == 5.0  # RosterRow pre-registered default
    assert unlisted["assumed_daily_turnover"] == 0.25
    assert unlisted["timeout_s"] == 900
    assert unlisted["weights_out"] is None


def test_snapshot_returns_copies_and_is_vintage_scoped(tmp_path):
    out = tmp_path / "returns"
    (out / "weights").mkdir(parents=True)
    (out / "alpha.jsonl").write_text('{"date":"d","return":0.01}\n')
    (out / "weights" / "alpha.jsonl").write_text('{"date":"d","weights":{"A":1.0}}\n')
    snap = runner.snapshot_returns(str(out), "2026-07-23", ok_names={"alpha"})
    assert (snap / "alpha.jsonl").read_text().startswith('{"date"')
    assert (snap / "weights" / "alpha.jsonl").exists()
    # A LATER vintage never touches the earlier one.
    (out / "alpha.jsonl").write_text('{"date":"d","return":0.99}\n')
    runner.snapshot_returns(str(out), "2026-07-30", ok_names={"alpha"})
    assert '"return":0.01' in (snap / "alpha.jsonl").read_text()


def test_snapshot_excludes_stale_failed_sleeves(tmp_path):
    """PANEL FINDING (HIGH): a sleeve that FAILED this run leaves last week's
    file in out_dir — it must NOT enter this week's vintage."""
    out = tmp_path / "returns"
    out.mkdir()
    (out / "fresh.jsonl").write_text("fresh\n")
    (out / "stale_from_last_week.jsonl").write_text("stale\n")
    snap = runner.snapshot_returns(str(out), "2026-07-23", ok_names={"fresh"})
    assert (snap / "fresh.jsonl").exists()
    assert not (snap / "stale_from_last_week.jsonl").exists()


def test_snapshot_same_asof_replaces_itself(tmp_path):
    out = tmp_path / "returns"
    out.mkdir()
    (out / "a.jsonl").write_text("v1\n")
    runner.snapshot_returns(str(out), "2026-07-23", ok_names={"a"})
    (out / "a.jsonl").write_text("v2\n")
    snap = runner.snapshot_returns(str(out), "2026-07-23", ok_names={"a"})
    assert (snap / "a.jsonl").read_text() == "v2\n"


def test_legacy_promotion_request_is_refused_before_gate_or_registry_use(tmp_path):
    from sibyl.research.rstrat_roster import RosterRow
    from sibyl.research.strategy_tournament import StrategyTournament, score_round_for_strategy_pnl
    from sibyl.research.tournament import ChallengerSpec

    t = StrategyTournament(
        domain="rstrat", state_path=tmp_path / "s.json", model_id_prefix="rstrat_"
    )

    class Reg:
        def __init__(self):
            self.promotions = []

        def get(self, mid):
            class E:
                status = "experimental"

            return E()

        def promote(self, mid, to_status):
            self.promotions.append(mid)

    reg = Reg()

    # good_sleeve gets the WINNING shape (week-varied high Sharpe — reuse the
    # T3 fixture pattern); the others get flat/noise shapes so good_sleeve
    # leads every scored round. NOT scaled copies (Sharpe is scale-invariant).
    #
    # NOTE (T10, adopting the T3-proven mean per the wave-2 KNOWN FIXTURE
    # RISK): the brief's literal mean (0.004 + 0.0001*week) saturates every
    # round's PSR to exactly 1.0 (n_trials=1 default) -> std_ic=0 -> DSR fails
    # for a test-fixture artifact, not gate behavior (same failure T3's own
    # docstring diagnosed). Using T3's proven mean (0.0007 + 0.0001*week)
    # keeps per-round PSR in (0, 1) so std_ic > 0 and the DSR gate is
    # exercised for real. Fixture-only change; production gate code untouched.
    def winning(week):
        return [0.0007 + 0.0001 * week + 0.01 * ((i % 5) - 2) / 2 for i in range(300)]

    def flat():
        return [0.002 * ((i % 3) - 1) for i in range(300)]

    for name in ("null_equal_weight", "no_weights_sleeve", "good_sleeve"):
        t.register_challenger(ChallengerSpec(name=name, parent_model_id=""))
    for wk in range(6):
        as_of = f"2026-06-{wk + 1:02d}"
        t.record_round(
            score_round_for_strategy_pnl(
                challenger_name="good_sleeve",
                as_of=as_of,
                domain="rstrat",
                returns=winning(wk),
            )
        )
        for name in ("null_equal_weight", "no_weights_sleeve"):
            t.record_round(
                score_round_for_strategy_pnl(
                    challenger_name=name, as_of=as_of, domain="rstrat", returns=flat()
                )
            )
    roster = {
        "null_equal_weight": RosterRow(name="null_equal_weight", kind="null"),
        "no_weights_sleeve": RosterRow(name="no_weights_sleeve", weights=True),
        "good_sleeve": RosterRow(name="good_sleeve", weights=True),
    }
    runner._maybe_auto_promote(
        t,
        reg,
        roster=roster,
        weights_emitted={"good_sleeve": 200, "no_weights_sleeve": 0, "null_equal_weight": 200},
    )
    assert reg.promotions == []


def test_run_requested_promotion_never_constructs_registry_rows(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    r_dir = tmp_path / "r"
    r_dir.mkdir()
    (r_dir / "alpha.R").write_text("# stub")
    observed: dict[str, object] = {}

    def spy_registry_entry(registry, *, name, script_path):
        observed["registry"] = registry
        return f"rstrat_{name}"

    def spy_refusal(tournament, registry, **kwargs):
        observed["promotion_registry"] = registry

    monkeypatch.setattr(runner, "_ensure_registry_entry", spy_registry_entry)
    monkeypatch.setattr(runner, "_maybe_auto_promote", spy_refusal)
    runner.run(
        as_of="2026-07-23",
        r_dir=str(r_dir),
        data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"),
        state_path=str(tmp_path / "state.json"),
        auto_promote=True,
        scorer=lambda *args, **kwargs: None,
    )

    assert observed == {"registry": None, "promotion_registry": None}


def test_legacy_cli_never_requests_auto_promotion(monkeypatch) -> None:
    observed: dict[str, object] = {}

    class EmptyTournament:
        def compute_leaderboard(self):
            return []

    def fake_run(**kwargs):
        observed.update(kwargs)
        return EmptyTournament()

    monkeypatch.setattr(runner, "run", fake_run)
    monkeypatch.setattr("sys.argv", ["run_r_strategies.py", "--as-of", "2026-07-23"])

    assert runner.main() == 0
    assert observed["auto_promote"] is False


def test_empty_roster_skips_promotion(tmp_path) -> None:
    """PANEL FINDING (fail-closed): an empty roster on a non-empty board means
    roster.toml is missing/unreadable on this host — roster_row's fail-open
    default would silently hand every entry kind="strategy" (a promotable
    default), stripping the nulls' protection. _maybe_auto_promote must refuse
    to decide on defaulted metadata and skip promotion entirely this run."""
    from sibyl.research.strategy_tournament import (
        StrategyTournament,
        score_round_for_strategy_pnl,
    )
    from sibyl.research.tournament import ChallengerSpec

    t = StrategyTournament(
        domain="rstrat", state_path=tmp_path / "s.json", model_id_prefix="rstrat_"
    )

    class Reg:
        def __init__(self):
            self.promotions = []

        def get(self, mid):
            class E:
                status = "experimental"

            return E()

        def promote(self, mid, to_status):
            self.promotions.append(mid)

    reg = Reg()

    # "x" gets the WINNING shape (week-varied high Sharpe — reuse the T3/T10
    # fixture pattern) so it would gate-pass and be promotion-eligible if the
    # roster were readable — the guard must trip on the empty roster alone,
    # not on any gate failure.
    def winning(week):
        return [0.0007 + 0.0001 * week + 0.01 * ((i % 5) - 2) / 2 for i in range(300)]

    t.register_challenger(ChallengerSpec(name="x", parent_model_id=""))
    for wk in range(6):
        as_of = f"2026-06-{wk + 1:02d}"
        t.record_round(
            score_round_for_strategy_pnl(
                challenger_name="x", as_of=as_of, domain="rstrat", returns=winning(wk)
            )
        )

    runner._maybe_auto_promote(t, reg, roster={}, weights_emitted={"x": 10})

    assert reg.promotions == []


def test_weights_emitted_ignores_stale_file_on_failed_run(tmp_path, monkeypatch) -> None:
    """FINDING 1 (review, T10): a stale weights file left on disk by a PRIOR
    successful run must NOT count as 'weights emitted this run' when THIS
    run's scorer fails/times out (returns None) for that sleeve. Verified via
    a spy on _maybe_auto_promote (run()'s only consumer of weights_emitted)."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")  # never hit a real PG
    r_dir = tmp_path / "r_strategies"
    r_dir.mkdir()
    (r_dir / "flaky.R").write_text("# stub\n")
    (r_dir / "roster.toml").write_text('[flaky]\nkind = "strategy"\nweights = true\n')
    out_dir = tmp_path / "out"
    weights_dir = out_dir / "weights"
    weights_dir.mkdir(parents=True)
    # STALE weights file from last week's successful run of this sleeve.
    (weights_dir / "flaky.jsonl").write_text('{"date":"2026-06-01","weights":{"AAPL":1.0}}\n')

    captured: dict[str, object] = {}

    def spy_maybe_auto_promote(tournament, registry, *, roster=None, weights_emitted=None):
        captured["weights_emitted"] = dict(weights_emitted or {})

    monkeypatch.setattr(runner, "_maybe_auto_promote", spy_maybe_auto_promote)

    runner.run(
        as_of="2026-07-23",
        r_dir=str(r_dir),
        data_dir=str(tmp_path),
        out_dir=str(out_dir),
        state_path=str(tmp_path / "state.json"),
        auto_promote=True,
        scorer=lambda *a, **k: None,  # THIS run's scoring failed for flaky
    )

    weights_emitted = captured["weights_emitted"]
    assert isinstance(weights_emitted, dict)
    assert weights_emitted["flaky"] == 0


def test_legacy_refusal_does_not_mutate_trial_floor(tmp_path) -> None:
    """Containment returns before obsolete R promotion-gate arithmetic."""
    from sibyl.research.rstrat_roster import RosterRow
    from sibyl.research.strategy_tournament import StrategyTournament

    t = StrategyTournament(
        domain="rstrat",
        state_path=tmp_path / "s.json",
        model_id_prefix="rstrat_",
        n_trials_floor=0,  # simulates PG unreachable this run
    )

    class Reg:
        def get(self, mid):
            class E:
                status = "experimental"

            return E()

        def promote(self, mid, to_status):
            pass

    for name in ("eligible_sleeve", "ineligible_2", "ineligible_3"):
        t.register_challenger(ChallengerSpec(name=name, parent_model_id=""))
    roster = {
        "eligible_sleeve": RosterRow(name="eligible_sleeve", weights=True),
        "ineligible_2": RosterRow(name="ineligible_2"),  # weights=False default
        "ineligible_3": RosterRow(name="ineligible_3"),  # weights=False default
    }
    assert t.n_trials_floor == 0
    board = t.compute_leaderboard()
    assert len(board) == 3  # all 3 challengers on the board (0 rounds still counts)

    runner._maybe_auto_promote(t, Reg(), roster=roster, weights_emitted={"eligible_sleeve": 200})

    assert t.n_trials_floor == 0


def test_parallel_run_records_in_discovery_order(tmp_path, monkeypatch):
    """Scoring may finish out of order; record_round order must stay
    deterministic (discovery order) so state files are reproducible."""
    import time

    from sibyl.research.strategy_tournament import score_round_for_strategy_pnl

    monkeypatch.chdir(tmp_path)
    r_dir = tmp_path / "r"
    r_dir.mkdir()
    for n in ("aaa", "bbb", "ccc"):
        (r_dir / f"{n}.R").write_text("# stub")

    def slow_scorer(script, *, challenger_name, **kw):
        time.sleep(0.2 if challenger_name == "aaa" else 0.0)  # aaa finishes LAST
        return score_round_for_strategy_pnl(
            challenger_name=challenger_name,
            as_of="2026-07-23",
            domain="rstrat",
            returns=[0.01, -0.005, 0.02],
        )

    t = runner.run(
        as_of="2026-07-23",
        r_dir=str(r_dir),
        data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"),
        state_path=str(tmp_path / "s.json"),
        auto_promote=False,
        scorer=slow_scorer,
        workers=3,
    )
    names = [r["challenger_name"] for r in t.state.rounds]
    assert names == ["aaa", "bbb", "ccc"]


def test_roster_timeout_and_cores_env_reach_scorer(tmp_path, monkeypatch):
    """The roster timeout tier AND all four thread-partitioning env pins
    (SIBYL_RSTRAT_CORES governs R-side mclapply; OMP/OPENBLAS/MKL_NUM_THREADS
    govern BLAS) must reach the scorer, all set to the same per-worker value."""
    monkeypatch.chdir(tmp_path)
    r_dir = tmp_path / "r"
    r_dir.mkdir()
    (r_dir / "heavy.R").write_text("# stub")
    (r_dir / "roster.toml").write_text('[heavy]\nkind = "strategy"\ntimeout_s = 1800\n')
    seen = {}

    def spy_scorer(script, *, challenger_name, timeout_s=None, extra_env=None, **kw):
        seen["timeout_s"] = timeout_s
        seen["extra_env"] = dict(extra_env or {})
        return None

    runner.run(
        as_of="2026-07-23",
        r_dir=str(r_dir),
        data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"),
        state_path=str(tmp_path / "s.json"),
        auto_promote=False,
        scorer=spy_scorer,
        workers=4,
    )
    assert seen["timeout_s"] == 1800
    env = seen["extra_env"]
    pins = ("SIBYL_RSTRAT_CORES", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")
    assert all(k in env for k in pins)  # all four thread pins present
    assert len({env[k] for k in pins}) == 1  # and set to the SAME value
    assert int(env["SIBYL_RSTRAT_CORES"]) >= 1


def test_run_writes_survivorship_bias_sidecar(tmp_path, monkeypatch) -> None:
    """run() must write a survivorship-bias metadata sidecar next to the
    leaderboard. The sidecar is fail-soft (never blocks scoring), contains
    universe='survivor', correct as_of date, and n_scored == len(ok_names)."""
    r_dir = _fake_r_dir(tmp_path)
    state = str(tmp_path / "state.json")
    monkeypatch.chdir(tmp_path)

    def fake_scorer(script, *, challenger_name, as_of, out_path, domain, data_dir, **_kw):
        # alpha scores, beta fails (None → no round recorded)
        return _round(challenger_name, ic=0.7) if challenger_name == "alpha" else None

    runner.run(
        as_of="2026-07-23",
        r_dir=r_dir,
        data_dir=str(tmp_path),
        out_dir=str(tmp_path / "out"),
        state_path=state,
        auto_promote=False,
        scorer=fake_scorer,
    )

    # Sidecar must exist next to the leaderboard
    meta_path = tmp_path / "data/research/tournament_leaderboard_rstrat.meta.json"
    assert meta_path.exists(), f"sidecar not found at {meta_path}"

    import json

    meta = json.loads(meta_path.read_text())
    # Verify content
    assert meta["universe"] == "survivor"
    assert meta["as_of"] == "2026-07-23"
    assert meta["n_scored"] == 1  # only alpha scored
    assert "455-ticker Alpaca-actives" in meta["note"]
    assert "survivor-shaped" in meta["note"]
