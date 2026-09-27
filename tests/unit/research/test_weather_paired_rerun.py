"""A re-run's weather round: the paired gate judges the LATEST record of each round.

``tournament_round.py --as-of S`` re-run over the same instant (late settlements, a
correction) records a SECOND round at ``round_at == S``: ``record_round`` appends, it does
not replace. And the round's family matrix is overwritten, so only the re-run's survives.
The paired gate's walk sorted the rounds by ``round_at`` with a STABLE sort, so the
FIRST-recorded (stale) twin was walked first, and the verdict depended on recording order.
Measured through ``record_round`` and ``_decide`` (2026-09-26), with a re-run whose gains
clear G2 but whose Briers fail climatology (G5):

- stale PASS, then the re-run: the stale record was counted, and the re-run, 0 s later, was
  SKIPPED as "not spaced" (G2 had passed it). So the correction was IGNORED, and the stale
  3-streak PROMOTED to shadow_production. The re-run alone reads climatology_floor.
- stale FAIL (G5), then a passing re-run: the stale record was judged, climatology_floor.
  The re-run alone reads paired_gate_pass.
- (A re-run that fails G2 itself stops the walk instead: streak_below_required.)

The base streak already resolves this tie last-wins (``rounds_by_at[round_at][name] = r``).
The paired gate now does the same: of several records at one ``round_at``, the
LAST-recorded, with a WARNING naming it. The verdict on a history with a re-run equals the
verdict on the history holding only the re-run.

The same PR normalises ``--as-of`` to UTC at STORAGE. It was validated by ``_utc`` but
stored raw, and ``round_at`` strings are ordered as strings, so a hand run at
``03:30-04:00`` (07:30Z) sorted OLDER than a ``06:42+00:00`` timer round.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from sibyl.research.tournament import RoundResult

from .test_weather_paired_gate import G, _decide, _good25, _key, _v3_tour

THETA = (0.5, 0.5)
# Gains 0.000..0.048: G2 passes them at the margin, but the challenger's Brier (about 0.5)
# is far above climatology's 0.16, so G5 fails (measured: the re-run alone is climatology_floor).
BAD25 = [g - 0.40 for g in _good25()]


def _rerun(t: Any, spec: Any, at: str, gains: list[float], week: int) -> None:
    """Record a RE-RUN of the round at ``at``, as the round script does on a second
    ``--as-of at``: one more RoundResult for the θ (and the baseline), and the round's
    family matrix OVERWRITTEN with the re-run's (tournament_round.py:655)."""
    keys = [_key(25 * week + j) for j in range(25)]
    row = [0.5 - g - 0.001 * week for g in gains]
    paired = {
        "baseline_brier": 0.5,
        "events": [[k, 0.5, b, 5] for k, b in zip(keys, row, strict=True)],
    }
    t.record_round(RoundResult("weather_v2_baseline", at, 0.5, 25, 125, pred_std=0.2))
    t.record_round(RoundResult(spec.name, at, 1 - sum(row) / 25, 25, 125, pred_std=0.2,
                               predictor_digest=spec.predictor_digest, paired=paired))  # fmt: skip
    t.state.family_matrices[at] = {
        "events": [[k, 0.5, 5] for k in keys],
        "b_ch": {spec.predictor_digest: row},
    }


def _verdict(t: Any, reg: Any, spec: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    import sibyl.research.verdicts as V

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw))
    d = _decide(t, reg)[spec.name]
    row = next(r for r in rows if r["subject_id"] == spec.name)
    pg = row["reason_detail"].get("paired_gate") or {}
    return {"code": d.reason.code, "promoted": d.promoted,
            "streak": [s["event_set_sha256"] for s in pg.get("streak", [])]}  # fmt: skip


@pytest.mark.parametrize(
    ("stale", "rerun"),
    [("fail", "pass"), ("pass", "fail")],
    ids=["stale-fail-then-rerun-pass", "stale-pass-then-rerun-fail"],
)
def test_a_rerun_is_judged_as_if_it_were_the_only_record_of_its_round(
    tmp_path, monkeypatch, stale, rerun
):
    gains = {"pass": _good25(), "fail": BAD25}
    # History A: the stale record, then the re-run of the same round_at.
    _, t, reg, specs = _v3_tour(tmp_path / "a", monkeypatch, {THETA: _good25()},
                                override={(THETA, 2): gains[stale]})  # fmt: skip
    (spec,) = specs.values()
    newest = max(t.state.family_matrices)
    _rerun(t, spec, newest, gains[rerun], week=2)
    with_rerun = _verdict(t, reg, spec, monkeypatch)
    # History B: only the re-run's record of that round.
    _, t2, reg2, specs2 = _v3_tour(tmp_path / "b", monkeypatch, {THETA: _good25()},
                                   override={(THETA, 2): gains[rerun]})  # fmt: skip
    (spec2,) = specs2.values()
    only_rerun = _verdict(t2, reg2, spec2, monkeypatch)
    assert with_rerun == only_rerun
    if rerun == "fail":
        assert not with_rerun["promoted"], "a failing correction never promotes"


def test_the_duplicate_round_at_is_named_in_a_warning(tmp_path, monkeypatch, caplog):
    _, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {THETA: _good25()})
    (spec,) = specs.values()
    newest = max(t.state.family_matrices)
    _rerun(t, spec, newest, _good25(), week=2)
    with caplog.at_level(logging.WARNING, logger="sibyl.research.tournament"):
        _verdict(t, reg, spec, monkeypatch)
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    # ONE warning per duplicated (challenger, round_at) per run, however many consumers
    # read the rounds: one for the θ, one for the baseline (whose round was re-run too).
    for name in (spec.name, "weather_v2_baseline"):
        mine = [m for m in msgs if newest in m and f"{name} has more than one record" in m]
        assert len(mine) == 1, msgs


def test_no_duplicate_no_warning_control(tmp_path, monkeypatch, caplog):
    _, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {THETA: _good25()})
    (spec,) = specs.values()
    with caplog.at_level(logging.WARNING, logger="sibyl.research.tournament"):
        v = _verdict(t, reg, spec, monkeypatch)
    assert v["code"] == G.PAIRED_GATE_PASS and v["promoted"]
    assert not [
        r for r in caplog.records if "round_at" in r.getMessage() and r.levelno == logging.WARNING
    ]


# ── --as-of is stored as UTC ────────────────────────────────────────────────────────

AS_OF_UTC = "2026-09-24T00:00:00+00:00"  # test_weather_venue_fitness.AS_OF
AS_OF_EDT = "2026-09-23T20:00:00-04:00"  # the same instant


@pytest.mark.parametrize(
    ("older", "newer"),
    [
        ("2026-10-12T06:42:05.123456+00:00", "2026-10-12T03:30:00-04:00"),  # 07:30Z is later
        ("2026-10-12T06:42:05+00:00", "2026-10-12T06:42:05.000001+00:00"),
        ("2026-10-12T06:42:05", "2026-10-12T08:42:06+02:00"),  # naive is UTC; 06:42:06Z
    ],
)
def test_as_of_is_stored_so_that_string_order_is_time_order(older, newer):
    from .test_weather_challenger import _round_script

    script = _round_script()
    a, b = script._as_of_utc(older), script._as_of_utc(newer)
    assert a < b, (a, b)
    assert a.endswith("+00:00") and b.endswith("+00:00")


def test_as_of_utc_matches_the_timer_format():
    from datetime import UTC, datetime

    from .test_weather_challenger import _round_script

    script = _round_script()
    now = datetime(2026, 10, 12, 6, 42, 5, 123456, tzinfo=UTC)
    assert script._as_of_utc(now.isoformat()) == now.isoformat()


def test_the_weekly_main_stores_an_offset_as_of_as_utc(tmp_path, monkeypatch):
    """Through the real weekly path: an --as-of given at -04:00 lands in the state (the
    round's matrix key and the θ's round_at) as the UTC isoformat of the same instant."""
    import sys
    from unittest.mock import MagicMock

    from sibyl.models.registry import ModelRegistry
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr
    from sibyl.research import weather_predictor as wp
    from sibyl.research.tournament import ChallengerSpec

    from .test_weather_challenger import BASE, EV_A, EV_B, REG, _round_script, _scorer
    from .test_weather_venue_fitness import AS_OF, _db_of

    assert AS_OF == AS_OF_UTC
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    t = tr._FACTORIES["weather"]()
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    reg = ModelRegistry(backend="json")
    spec = wp.register_weather_challenger(
        t, reg, a=0.5, b=0.5, models_root=tmp_path / "models",
        theta_list_sha=wp.FAMILY_THETAS_V1_SHA,
    )  # fmt: skip
    monkeypatch.setattr(
        sys, "argv",
        ["tournament_round.py", "--domain", "weather", "--all-active", "--as-of", AS_OF_EDT],
    )  # fmt: skip
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert _round_script().main() == 0
    monkeypatch.setattr(tr, "_INSTANCES", {})
    state = tr.get_tournament("weather").state
    assert set(state.family_matrices) == {AS_OF_UTC}
    theta_ats = {r["round_at"] for r in state.rounds if r["challenger_name"] == spec.name}
    assert theta_ats == {AS_OF_UTC}


@pytest.mark.parametrize(
    ("domain", "typed", "stored"),
    [
        ("equities", "2026-09-29", "2026-09-29"),
        ("equities", "2026-09-29T02:36:00-04:00", "2026-09-29T02:36:00-04:00"),
        ("crypto", "2026-09-29T06:41:58Z", "2026-09-29T06:41:58Z"),
        ("weather", AS_OF_EDT, AS_OF_UTC),
    ],
)
def test_only_weather_normalises_the_as_of(monkeypatch, domain, typed, stored):
    """Round 3 [CODE] 1: normalising --as-of for EVERY domain moved a production-domain
    decision (an equities re-run of a date-only round stored a second, differently keyed
    round, and the strict gate's streak fell from 5 to 1). Only weather stores UTC; every
    other domain's --as-of is scored and stored exactly as typed, as before."""
    import sys
    from unittest.mock import MagicMock

    from sibyl.research import tournament_registry as tr

    from .test_weather_challenger import _round_script

    mod = _round_script()
    seen: list[str] = []
    # main() imports these from the registry at call time.
    monkeypatch.setattr(tr, "get_tournament_or_none", lambda d: MagicMock(domain=d))
    monkeypatch.setattr(tr, "get_scorer_or_none", lambda d: MagicMock())
    monkeypatch.setattr(mod, "score_active_challengers",
                        lambda **kw: seen.append(kw["as_of"]) or [])  # fmt: skip
    monkeypatch.setattr(mod, "complete_pending_tickets", lambda **kw: {})
    monkeypatch.setattr(mod, "record_family_matrix", lambda **kw: "stub")
    monkeypatch.setattr(sys, "argv", ["tournament_round.py", "--domain", domain, "--all-active",
                                      "--as-of", typed, "--skip-promote"])  # fmt: skip
    assert mod.main() == 0
    assert seen == [stored]


def test_as_of_utc_refuses_an_unparsed_stamp():
    """main() rejects a bad --as-of at parse time. The helper also refuses, so a caller
    that skips that check can never store an unparsed stamp as a round_at."""
    from .test_weather_challenger import _round_script

    with pytest.raises(ValueError, match="not an ISO-8601 timestamp"):
        _round_script()._as_of_utc("2026-13-45")


# ── Round 2 (tau's panel, 2026-09-26): the dedupe is ONE rule at the persistence seam ──
#
# Round 1 deduped inside _paired_verdict only, but every consumer reads rounds_for, which
# returned EVERY record: the leaderboard's mean_ic / std_ic / ic_ir / n_rounds, the DSR's n,
# and the lead streak. One manual re-run counted a round TWICE. Now WeatherTournament keeps
# the last record of each round (keyed on the UTC instant) wherever rounds are read, and
# record_round stores round_at as UTC.


def _board(t: Any) -> dict[str, dict[str, Any]]:
    """Every leaderboard statistic, per challenger, except the wall-clock stamp."""
    import dataclasses

    return {
        e.challenger_name: {k: v for k, v in dataclasses.asdict(e).items() if k != "last_updated"}
        for e in t.compute_leaderboard()
    }


@pytest.mark.parametrize(
    ("stale", "rerun"),
    [("fail", "pass"), ("pass", "fail"), ("pass", "pass")],
    ids=["stale-fail-then-rerun-pass", "stale-pass-then-rerun-fail", "exact-duplicate"],
)
def test_a_rerun_leaves_every_leaderboard_statistic_as_if_it_were_the_only_record(
    tmp_path, monkeypatch, stale, rerun
):
    """mean_ic, std_ic, ic_ir, n_rounds, the DSR and the lead streak, for the θ AND the
    baseline, all equal the history that holds only the re-run."""
    gains = {"pass": _good25(), "fail": BAD25}
    _, t, reg, specs = _v3_tour(tmp_path / "a", monkeypatch, {THETA: _good25()},
                                override={(THETA, 2): gains[stale]})  # fmt: skip
    (spec,) = specs.values()
    _rerun(t, spec, max(t.state.family_matrices), gains[rerun], week=2)
    _, t2, _, _ = _v3_tour(tmp_path / "b", monkeypatch, {THETA: _good25()},
                           override={(THETA, 2): gains[rerun]})  # fmt: skip
    a, b = _board(t), _board(t2)
    assert a == b
    assert a[spec.name]["n_rounds"] == 3, "one round, counted once"


def test_mixed_offset_stored_records_dedupe_and_sort_in_utc(tmp_path, monkeypatch):
    """LEGACY records, written before record_round normalised: the same instant under
    another offset is the same round, and the last-recorded one wins. rounds_for hands
    every consumer UTC round_at strings, so string order is time order."""
    _, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {THETA: _good25()})
    (spec,) = specs.values()
    newest = max(t.state.family_matrices)  # 2026-10-05T17:00:00+00:00
    legacy = dict(next(r for r in reversed(t.state.rounds)
                       if r["challenger_name"] == spec.name and r["round_at"] == newest))  # fmt: skip
    legacy["round_at"] = "2026-10-05T13:00:00-04:00"  # the same instant, stored raw
    t.state.rounds.append(legacy)  # bypasses record_round, as an old state file would
    ats = [r.round_at for r in t.rounds_for(spec.name)]
    assert ats == sorted(ats) and len(ats) == len(set(ats)) == 3
    assert all(a.endswith("+00:00") for a in ats) and newest in ats
    _, t2, _, _ = _v3_tour(tmp_path / "b", monkeypatch, {THETA: _good25()})
    assert _board(t) == _board(t2)


def test_record_round_stores_utc_and_refuses_an_unparsable_stamp(tmp_path, monkeypatch):
    _, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {THETA: _good25()}, rounds=1)
    before = len(t.state.rounds)
    t.record_round(RoundResult("weather_v2_baseline", "2026-10-12T03:30:00-04:00", 0.5, 25, 125,
                               pred_std=0.2))  # fmt: skip
    assert t.state.rounds[before]["round_at"] == "2026-10-12T07:30:00+00:00"
    with pytest.raises(ValueError, match="round_at"):
        t.record_round(RoundResult("weather_v2_baseline", "2026-13-45", 0.5, 25, 125, pred_std=0.2))
    assert len(t.state.rounds) == before + 1, "a refused stamp stores nothing"


def test_every_weather_consumer_sees_one_record_for_a_duplicated_round(tmp_path, monkeypatch):
    """Override coverage, consumer by consumer: the baseline bar (_measured_baseline_ic),
    the posterior floor's round history, the paired walk's inputs, and the base lead
    streak (which reads state.rounds RAW, so it relies on record_round storing UTC)."""
    from sibyl.research import tournament_posteriors as tp

    seen: dict[str, list[Any]] = {"posterior": [], "walk": []}
    monkeypatch.setattr(tp, "posterior_confidence",
                        lambda domain, ref, rounds, **kw: (seen["posterior"].append(list(rounds)),
                                                          (True, 1.0, "spy"))[1])  # fmt: skip
    real_assess = G.assess
    monkeypatch.setattr(G, "assess",
                        lambda rounds, **kw: (seen["walk"].append([r.round_at for r in rounds]),
                                              real_assess(rounds, **kw))[1])  # fmt: skip

    def probe(t: Any, name: str) -> dict[str, Any]:
        seen["posterior"].clear()
        seen["walk"].clear()
        entry = next(e for e in t.compute_leaderboard() if e.challenger_name == name)
        t._posterior_floor(entry, 0.5, 1)
        t._paired_verdict(name, G.PAIRED_GATE_V1)
        return {
            "baseline_bar": t._measured_baseline_ic(),
            "posterior_rounds": seen["posterior"][-1],
            "walk_rounds": sorted(seen["walk"][-1]),
            "lead_streak": {
                n: t._consecutive_lead_streak(n) for n in (name, "weather_v2_baseline")
            },
        }

    _, t, _, specs = _v3_tour(tmp_path / "a", monkeypatch, {THETA: _good25()})
    (spec,) = specs.values()
    _rerun(t, spec, max(t.state.family_matrices), _good25(), week=2)
    _, t2, _, specs2 = _v3_tour(tmp_path / "b", monkeypatch, {THETA: _good25()})
    a, b = probe(t, spec.name), probe(t2, next(iter(specs2.values())).name)
    assert a == b
    assert len(a["walk_rounds"]) == len(a["posterior_rounds"]) == 3


def test_a_legacy_matrix_key_under_another_offset_still_matches_its_round(tmp_path, monkeypatch):
    """A family matrix stored under a non-UTC spelling of its round's instant (a state file
    written before --as-of was normalised) is still that round's matrix. The walk uses
    the max-stat on it, never the Bonferroni fallback a missing matrix forces."""
    import sibyl.research.verdicts as V

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw))
    _, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {THETA: _good25()})
    (spec,) = specs.values()
    newest = max(t.state.family_matrices)
    assert newest == "2026-10-05T17:00:00+00:00"
    t.state.family_matrices["2026-10-05T13:00:00-04:00"] = t.state.family_matrices.pop(newest)
    _decide(t, reg)
    pg = next(r for r in rows if r["subject_id"] == spec.name)["reason_detail"]["paired_gate"]
    assert [s["method"] for s in pg["streak"]] == ["maxstat"] * 3


def test_a_failed_rerun_drops_a_legacy_offset_keyed_stale_matrix(tmp_path, monkeypatch):
    """Round 3 [CODE] 3: a re-run whose matrix cannot be built must drop the EARLIER
    run's matrix for the same instant, whatever offset its key was stored under. Popping
    only the exact UTC string left a legacy "-04:00" key in place, which the walk then
    matched to the round and judged by max-stat on stale rows (the base dropped it:
    Bonferroni)."""
    import sibyl.research.verdicts as V
    from sibyl.research import weather_fitness as wf

    from .test_weather_challenger import _round_script

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw))
    _, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {THETA: _good25()})
    (spec,) = specs.values()
    newest = max(t.state.family_matrices)
    t.state.family_matrices["2026-10-05T13:00:00-04:00"] = t.state.family_matrices.pop(newest)
    monkeypatch.setattr(wf, "score_family_round", lambda **kw: "n_events=1 (insufficient)")
    note = _round_script().record_family_matrix(tournament=t, as_of=newest, window_days=7)
    assert note.startswith("no matrix")
    assert all(k not in t.state.family_matrices for k in (newest, "2026-10-05T13:00:00-04:00"))
    _decide(t, reg)
    pg = next(r for r in rows if r["subject_id"] == spec.name)["reason_detail"]["paired_gate"]
    # The streak is listed newest first (weather_paired_gate.paired_streak).
    assert [s["method"] for s in pg["streak"]] == ["bonferroni", "maxstat", "maxstat"]


def test_dropping_a_stale_matrix_never_touches_another_instant(tmp_path, monkeypatch):
    from .test_weather_challenger import _round_script

    _, t, _, _ = _v3_tour(tmp_path, monkeypatch, {THETA: _good25()})
    keys = sorted(t.state.family_matrices)
    _round_script()._drop_stale_matrix(t, "2026-10-05T17:00:01+00:00")  # one second off
    assert sorted(t.state.family_matrices) == keys


def test_the_lead_streak_groups_legacy_mixed_offset_rounds_by_instant(tmp_path, monkeypatch):
    """Round 3 [CODE] 2: the lead streak grouped state.rounds by the RAW round_at string.
    Legacy storage with one round under a -04:00 spelling split that round into two
    cohorts (the θ alone in one, the baseline alone in the other), so the streak broke
    there while the deduped state had none. It now reads the deduped records. The
    control: the base grouping on the same legacy state gives a different streak."""
    from sibyl.research.tournament import Tournament

    _, canon, _, specs = _v3_tour(tmp_path / "a", monkeypatch, {THETA: _good25()})
    (spec,) = specs.values()
    _, legacy, _, _ = _v3_tour(tmp_path / "b", monkeypatch, {THETA: _good25()})
    newest = max(r["round_at"] for r in legacy.state.rounds)
    assert newest == "2026-10-05T17:00:00+00:00"
    for raw in legacy.state.rounds:  # a state written before round_at was stored as UTC
        if raw["round_at"] == newest and raw["challenger_name"] == spec.name:
            raw["round_at"] = "2026-10-05T13:00:00-04:00"
    want = canon._consecutive_lead_streak(spec.name)
    assert want > 0, "the fixture's θ must lead, or the comparison proves nothing"
    assert legacy._consecutive_lead_streak(spec.name) == want
    board = {e.challenger_name: e for e in legacy.compute_leaderboard()}
    canon_board = {e.challenger_name: e for e in canon.compute_leaderboard()}
    assert (
        board[spec.name].consecutive_lead_rounds == canon_board[spec.name].consecutive_lead_rounds
    )
    assert Tournament._lead_cohorts(legacy) != Tournament._lead_cohorts(canon)
    assert Tournament._consecutive_lead_streak.__get__(legacy)(spec.name) == want  # dispatch
