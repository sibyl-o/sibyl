"""The weekly weather run's family record (ADR-026 Amendment 2026-09-26, M1).

``research_verdicts`` rows carry no run identity: ``no_mean_ic`` rows are keyed once per
bar version, ``paired_gate.judged.round_at`` is a θ's newest RECORDED round, and a
family θ that is not on the leaderboard gets no decision row at all
(``auto_promote_eligible`` iterates the leaderboard). So "every family θ was judged in
the newest run" could not be read. Each bar-v3 run now archives ONE ``family_run`` row
that enumerates the REGISTRY's family, with each member's decision, judged record, and
scored-round count.

Tau's conditions, pinned here:
- the write runs after every decision of the run is final, and is fail-soft;
- a write failure (a raise, or a write that returns nothing) changes NO decision and NO
  promotion;
- the run's decisions are identical with the write stubbed out;
- the outcome is PASS (a θ promoted) or INSUFFICIENT, NEVER FAIL, because
  ``recent_failures`` reads FAIL/ABANDONED rows as "ideas already tried and failed".
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from .test_weather_paired_gate import _decide, _good25, _v3_tour

A, B, C = (0.5, 0.5), (0.25, 0.75), (2 / 3, 1 / 3)
BAD25 = [g - 0.40 for g in _good25()]  # G5 fails: the challenger's Brier ~0.5 > 0.16


def _capture(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    import sibyl.research.verdicts as V

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw) or 1)
    return rows


def _runs(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if r["subject_kind"] == "family_run"]


def _tour(tmp_path, monkeypatch, gains=None, **kw):
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, gains or {A: _good25()}, **kw)
    t.run_as_of = max(t.state.family_matrices)  # the round script attaches its as_of
    return wp, t, reg, specs


def test_a_v3_run_archives_one_row_listing_the_registrys_family(tmp_path, monkeypatch):
    """Every family θ in the REGISTRY is a member. A θ that never scored is still on the
    leaderboard (every active challenger is), with no_mean_ic and ZERO scored rounds: the
    count M1's never-scored rule reads. A RETIRED θ is off the board, with no decision."""
    from sibyl.research import weather_predictor as wp_mod

    rows = _capture(monkeypatch)
    wp, t, reg, specs = _tour(tmp_path, monkeypatch, {A: _good25(), B: _good25(), C: _good25()},
                              weeks={B: set(), C: set()})  # fmt: skip
    t.deactivate_challenger(specs[C].name, reason="test: retired", registry=reg)
    _decide(t, reg)
    (run,) = _runs(rows)
    assert run["stage"] == "weekly_run" and run["domain"] == "weather"
    assert run["subject_id"] == wp_mod.FAMILY_TAG
    d = run["reason_detail"]
    family = {e.model_id: e for e in wp_mod._family_rows(reg).values()}
    assert {m["name"] for m in d["family"]} == set(family)
    assert d["as_of"] == t.run_as_of and d["k"] == wp_mod.family_trial_count(reg)
    by_name = {m["name"]: m for m in d["family"]}
    scored, unscored = by_name[specs[A].name], by_name[specs[B].name]
    assert scored["on_leaderboard"] and scored["decision"] and scored["n_scored_rounds"] == 3
    assert scored["judged"] is not None and scored["judged"]["method"] in {"maxstat", "bonferroni"}
    assert unscored["on_leaderboard"] and unscored["decision"] == "no_mean_ic"
    assert unscored["n_scored_rounds"] == 0 and unscored["judged"] is None
    assert unscored["eligible_runs"] == 3, "three runs fell after its registration"
    retired = by_name[specs[C].name]
    assert not retired["on_leaderboard"] and retired["decision"] is None
    # The statuses the probe keys on: registered rows are experimental, retired ones
    # deprecated (scripts/check_v111_weather.py RETIRED_STATUS).
    assert unscored["status"] == "experimental" and retired["status"] == "deprecated"
    assert run["bar"]["bar_version"] == "weather-venue-bar-v3"
    json.dumps(run["reason_detail"], allow_nan=False)


def test_a_registry_row_with_no_tournament_entry_counts_runs_from_its_registry_time(
    tmp_path, monkeypatch
):
    """``register_weather_challenger`` writes the registry row FIRST. If the tournament
    registration then fails, the row exists with no challenger: it can never score, and
    with no registration time it would read "not yet judged" forever, so M1 could pass
    over it. Its clock runs from the ROW's registration time instead."""
    rows = _capture(monkeypatch)
    wp, t, reg, specs = _tour(tmp_path, monkeypatch, {A: _good25(), B: _good25()},
                              weeks={B: set()})  # fmt: skip
    t.state.challengers.pop(specs[B].name)  # the half-registered θ
    _decide(t, reg)
    (run,) = _runs(rows)
    orphan = {m["name"]: m for m in run["reason_detail"]["family"]}[specs[B].name]
    assert orphan["challenger"] is None and orphan["n_scored_rounds"] == 0
    assert orphan["registered_at"] is not None
    assert orphan["eligible_runs"] == 3


def test_a_retired_thetas_clock_stops_at_its_retirement(tmp_path, monkeypatch):
    """tau (2026-09-27): the eligible-run clock counts runs while the θ is active. The
    tournament stamps the retirement time (the base records none); runs after it are
    not counted. The tour's runs fall at REG + 1, 8 and 15 days."""
    from datetime import timedelta

    from .test_weather_challenger import REG

    rows = _capture(monkeypatch)
    wp, t, reg, specs = _tour(tmp_path, monkeypatch, {A: _good25(), B: _good25()},
                              weeks={B: set()})  # fmt: skip
    retired_at = REG + timedelta(days=9)  # after the 2nd run, before the 3rd
    monkeypatch.setattr(wp, "_utcnow", lambda: retired_at)
    t.deactivate_challenger(specs[B].name, reason="test: retired", registry=reg)
    assert t.state.challengers[specs[B].name]["deactivated_at"] == retired_at.isoformat()
    _decide(t, reg)
    (run,) = _runs(rows)
    member = {m["name"]: m for m in run["reason_detail"]["family"]}[specs[B].name]
    assert member["deactivated_at"] == retired_at.isoformat()
    assert member["eligible_runs"] == 2


def test_a_run_at_the_registration_instant_is_not_eligible(tmp_path, monkeypatch):
    """Eligible means registered < round_at: a run at the very instant of registration is
    not after it. B's registration is moved onto the first run's instant, so 2 of the 3
    runs count."""
    rows = _capture(monkeypatch)
    wp, t, reg, specs = _tour(tmp_path, monkeypatch, {A: _good25(), B: _good25()},
                              weeks={B: set()})  # fmt: skip
    first = min(r["round_at"] for r in t.state.rounds)
    t.state.challengers[specs[B].name]["registered_at"] = first
    _decide(t, reg)
    (run,) = _runs(rows)
    member = {m["name"]: m for m in run["reason_detail"]["family"]}[specs[B].name]
    assert member["registered_at"] == first and member["eligible_runs"] == 2


def _unscored_rounds(t, name: str) -> None:
    """What production records for a θ its scorer cannot score: an ic=None round every
    week (score_round_for_weather_challenger's _unscored; tournament_round records every
    active challenger's result whatever its ic)."""
    from sibyl.research.tournament import RoundResult

    ats = sorted({r["round_at"] for r in t.state.rounds})
    for at in ats:
        t.record_round(RoundResult(name, at, None, 0, 0, notes="FAIL-CLOSED (test)"))


def test_f1_an_unscored_round_is_not_a_scored_round(tmp_path, monkeypatch):
    """tau's F1: n_scored_rounds counted every recorded round, and production records an
    ic=None round weekly for a θ that fails closed, so the never-scored θ M1(ii) exists
    for had n_scored_rounds = 3. Only a round with an ic counts."""
    rows = _capture(monkeypatch)
    wp, t, reg, specs = _tour(tmp_path, monkeypatch, {A: _good25(), B: _good25()},
                              weeks={B: set()})  # fmt: skip
    _unscored_rounds(t, specs[B].name)
    assert [r.ic for r in t.rounds_for(specs[B].name)] == [None, None, None]
    _decide(t, reg)
    (run,) = _runs(rows)
    member = {m["name"]: m for m in run["reason_detail"]["family"]}[specs[B].name]
    assert member["n_scored_rounds"] == 0 and member["eligible_runs"] == 3


def test_f11_rounds_after_the_runs_as_of_are_not_counted(tmp_path, monkeypatch):
    """The record describes the run AT run_as_of: a later round (a backdated re-run) is
    neither an eligible run nor a scored round of it."""
    rows = _capture(monkeypatch)
    wp, t, reg, specs = _tour(tmp_path, monkeypatch, {A: _good25(), B: _good25()},
                              weeks={B: set()})  # fmt: skip
    ats = sorted({r["round_at"] for r in t.state.rounds})
    t.run_as_of = ats[1]  # the second of three runs
    _decide(t, reg)
    (run,) = _runs(rows)
    by = {m["name"]: m for m in run["reason_detail"]["family"]}
    assert by[specs[B].name]["eligible_runs"] == 2
    assert by[specs[A].name]["n_scored_rounds"] == 2


def test_f5_a_run_with_no_baseline_round_records_a_refusal_and_says_why(
    tmp_path, monkeypatch, caplog
):
    """The eligible-run clock is the baseline's round instants. A run whose baseline round
    is missing would be uncounted, so its family record is refused at ERROR, and the
    refusal itself is RECORDED as a tombstone (round 3): the probe then reads the refusal,
    never the previous run's record as current."""
    from datetime import datetime, timedelta

    rows = _capture(monkeypatch)
    wp, t, reg, specs = _tour(tmp_path, monkeypatch, {A: _good25()})
    t.run_as_of = (
        datetime.fromisoformat(max(t.state.family_matrices)) + timedelta(hours=1)
    ).isoformat()
    with caplog.at_level(logging.ERROR, logger="sibyl.research.tournament"):
        _decide(t, reg)
    (tomb,) = _runs(rows)
    # The WHOLE row, so a change to any field of the shared tombstone writer
    # (WeatherTournament._write_refused_run) fails here. The key carries the wall clock.
    import re

    key = tomb["idempotency_key"]
    assert re.fullmatch(
        rf"weekly_run:weather:{t.PROMOTION_BAR.digest()[:16]}:{re.escape(t.run_as_of)}:\S+", key
    ), key
    assert tomb == {
        "subject_kind": "family_run",
        "subject_id": wp.FAMILY_TAG,
        "domain": "weather",
        "definition": {"family_tag": wp.FAMILY_TAG, "family_version": wp.FAMILY_VERSION},
        "outcome": "INSUFFICIENT",
        "stage": "weekly_run",
        "reason_code": "refused:no_baseline_round",
        "reason_detail": {
            "as_of": t.run_as_of,
            "refused": "no_baseline_round",
            "detail": "the run has no baseline round in the tournament state",
        },
        "bar": t._verdict_bar(),
        "n_observations": 0,
        "idempotency_key": key,
        "source": "tournament",
        "written_by": "auto:tournament",
        "write_trigger": "tournament.py:weekly_run",
    }
    assert any(
        "no baseline round" in r.getMessage() for r in caplog.records if r.levelno == logging.ERROR
    )


def test_a_promotion_is_pass_and_no_promotion_is_insufficient_never_fail(tmp_path, monkeypatch):
    rows = _capture(monkeypatch)
    _, t, reg, _ = _tour(tmp_path / "p", monkeypatch)
    _decide(t, reg)
    (promoted,) = _runs(rows)
    assert promoted["outcome"] == "PASS" and promoted["reason_code"].startswith("promoted:")
    rows.clear()
    _, t2, reg2, _ = _tour(tmp_path / "n", monkeypatch, {A: BAD25})
    _decide(t2, reg2)
    (none,) = _runs(rows)
    assert none["outcome"] == "INSUFFICIENT" and none["reason_code"] == "no_promotion"


def test_a_rerun_appends_a_second_row(tmp_path, monkeypatch):
    rows = _capture(monkeypatch)
    _, t, reg, specs = _tour(tmp_path, monkeypatch, {A: BAD25})
    _decide(t, reg)
    _decide(t, reg)
    keys = [r["idempotency_key"] for r in _runs(rows)]
    assert len(keys) == 2 and len(set(keys)) == 2


def test_no_row_without_the_rounds_as_of_or_without_a_paired_gate(tmp_path, monkeypatch):
    from sibyl.research.tournament import WEATHER_PROMOTION_BAR_V2

    rows = _capture(monkeypatch)
    _, t, reg, _ = _v3_tour(tmp_path / "a", monkeypatch, {A: _good25()})  # no run_as_of
    _decide(t, reg)
    assert _runs(rows) == []
    _, t2, reg2, _ = _tour(tmp_path / "b", monkeypatch)
    t2.PROMOTION_BAR = WEATHER_PROMOTION_BAR_V2
    t2.AUTO_PROMOTE_STREAK_REQUIRED = t2.promotion_streak_required = 4  # v2's own bar
    _decide(t2, reg2)
    assert _runs(rows) == []


def _decisions_and_promotions(tmp_path, monkeypatch, write: Any) -> tuple[list[Any], list[Any]]:
    """One run's decisions and promotions, with the family-run write replaced by
    ``write``. The registry is patched per INSTANCE, so two runs in one test never chain."""
    import sibyl.research.verdicts as V

    monkeypatch.setattr(V, "record_verdict",
                        lambda db, **kw: write(kw) if kw["subject_kind"] == "family_run" else 1)  # fmt: skip
    _, t, reg, _ = _tour(tmp_path, monkeypatch, {A: _good25(), C: _good25()})
    promoted: list[Any] = []
    real_promote = reg.promote
    monkeypatch.setattr(reg, "promote",
                        lambda m, to_status="production": (promoted.append((m, to_status)),
                                                           real_promote(m, to_status=to_status))[1])  # fmt: skip
    # The weather flip is a conditional transition (RSI S3a-1 (b)), not a promote.
    real_transition = reg.transition
    monkeypatch.setattr(reg, "transition",
                        lambda m, **kw: (promoted.append((m, kw["to"])),
                                         real_transition(m, **kw))[1])  # fmt: skip
    # Plain tuples: dataclasses.asdict deep-copies Reason (a str with an enum slot) and
    # cannot rebuild it.
    decisions = [
        (d.challenger_name, d.model_id, d.promoted, str(d.reason), getattr(d.reason, "code", None))
        for d in t.auto_promote_eligible(t.compute_leaderboard(), reg, _verdict_db=object())
    ]
    return decisions, promoted


def _raise(kw: dict[str, Any]) -> Any:
    raise RuntimeError("archive down")


@pytest.mark.parametrize("write", [_raise, lambda kw: None], ids=["raises", "writes-nothing"])
def test_a_failed_write_changes_no_decision_and_no_promotion(tmp_path, monkeypatch, caplog, write):
    """The control is the same run with the write stubbed to succeed: identical
    decisions and identical promotions."""
    control = _decisions_and_promotions(tmp_path / "c", monkeypatch, lambda kw: 1)
    with caplog.at_level(logging.ERROR, logger="sibyl.research.tournament"):
        failed = _decisions_and_promotions(tmp_path / "f", monkeypatch, write)
    assert failed == control
    assert control[1], "precondition: the run promotes, so a promotion could have changed"
    if write is _raise:
        assert any("family_run" in r.getMessage() for r in caplog.records
                   if r.levelno >= logging.ERROR)  # fmt: skip


def test_the_write_comes_after_every_decision_is_final(tmp_path, monkeypatch):
    """The family row is the LAST archive write of the run, after the promotion."""
    import sibyl.research.verdicts as V

    events: list[str] = []
    monkeypatch.setattr(V, "record_verdict",
                        lambda db, **kw: events.append(kw["subject_kind"]) or 1)  # fmt: skip
    _, t, reg, _ = _tour(tmp_path, monkeypatch)
    real_promote = reg.promote
    monkeypatch.setattr(reg, "promote",
                        lambda m, to_status="production": (events.append("promote"),
                                                           real_promote(m, to_status=to_status))[1])  # fmt: skip
    # The weather flip is a conditional transition (RSI S3a-1 (b)), not a promote.
    real_transition = reg.transition
    monkeypatch.setattr(reg, "transition",
                        lambda m, **kw: (events.append("promote"), real_transition(m, **kw))[1])  # fmt: skip
    _decide(t, reg)
    assert "promote" in events and events[-1] == "family_run"


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(["--all-active"], "AS_OF"), (["--max-tickets", "0"], None)],
    ids=["weekly-all-active", "daily-ticket-mode"],
)
def test_the_round_script_attaches_its_as_of_on_the_weekly_run_only(
    tmp_path, monkeypatch, mode, expected
):
    """maybe_auto_promote receives a tournament whose run_as_of is the run's as_of in the
    weekly all-active run. gmk also ran a DAILY ticket-mode unit
    (sibyl-tournament-weather.service) whose promote step read the same state and scored no
    round: it must not append a family_run row every day, because M1's record is one per
    weekly run. The script now REFUSES weather ticket mode outright (rc 2, before anything
    is read), so that run never reaches the promote step at all."""
    from .test_weather_challenger import _round_script

    mod = _round_script()
    seen: list[Any] = []
    monkeypatch.setattr(mod, "maybe_auto_promote",
                        lambda tournament, dry_run: seen.append(getattr(tournament, "run_as_of", "UNSET"))
                        or {"n_entries": 0, "n_promoted": 0})  # fmt: skip
    import sys
    from unittest.mock import MagicMock

    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr
    from sibyl.research.tournament import ChallengerSpec

    from .test_weather_challenger import BASE, EV_A, EV_B, REG, _scorer
    from .test_weather_venue_fitness import AS_OF, _db_of

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    from sibyl.research import weather_predictor as wp

    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    t = tr._FACTORIES["weather"]()
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    monkeypatch.setattr(sys, "argv",
                        ["tournament_round.py", "--domain", "weather", *mode, "--as-of", AS_OF])  # fmt: skip
    monkeypatch.setattr(tr, "_INSTANCES", {})
    if expected is None:
        # Refused, and it leaves no trace: no verdict row of any kind (a family_run row
        # or its refusal tombstone, both record_verdict calls), no promote call, and every
        # file under the run's cwd (the v3 state included) byte-identical.
        rows = _capture(monkeypatch)
        before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
        with pytest.raises(SystemExit) as refused:
            mod.main()
        assert refused.value.code == 2 and seen == [] and rows == []
        assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
        return
    assert mod.main() == 0
    assert seen == [AS_OF]
