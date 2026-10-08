"""The #2498 re-score: ``--rule identity-baseline`` and ``--through`` (ADR-026 amendment
2026-10-08, D1 = R: rounds 1 and 2 re-scored under the identity-scored incumbent).

The rule is read from the PERSISTED matrix alone: every θ row and cell count must be
unchanged, and every event's new b_base must be the persisted identity row. The "persisted"
round 1 is the G2a-rule matrix (what the 2026-10-11 re-score records, frozen); the re-run is
the matrix #2498's scorer gives on the same REAL rows. ``--through`` widens the later-round
guard to a re-score session; under the rule, rounds are re-scored oldest first. Driven
through the real ``main()`` on a real ``WeatherTournament``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import weather_fitness as wf
from sibyl.research.tournament import WeatherTournament

from ..research.test_weather_g2_rest_cell import FIX, ROUND1_AT, _db, _matrix, _round1
from .test_weather_rescore_round import (
    LOADED,
    OK_SUMMARY,
    PERSISTED,
    STATE,
    _before,
    _main,
    _name,
    _record,
    _Registry,
    _write,
    rr,
)

#: Round 2's round_at (the 2026-10-12 timer's instant; any later instant would do).
ROUND2_AT = "2026-10-12T06:49:40+00:00"
G2A: dict[str, Any] = json.loads((FIX / "round1_g2a_matrix_20261005.json").read_text())["matrix"]
RULE = ["--rule", "identity-baseline"]


@pytest.fixture(scope="module")
def new() -> dict[str, Any]:
    """Round 1 on #2498's scorer: the identity-scored incumbent."""
    return json.loads(json.dumps(_matrix(_db(_round1()["events"]))))


@pytest.fixture(scope="module")
def identity() -> str:
    return rr.identity_digest()


def _with(matrix: dict[str, Any], edit: Any) -> dict[str, Any]:
    out: dict[str, Any] = json.loads(json.dumps(matrix))
    edit(out)
    return out


def _at(rec: dict[str, Any], round_at: str) -> dict[str, Any]:
    return {**rec, "round_at": round_at}


def _state(r1: dict[str, Any], r2: dict[str, Any] | None = None) -> dict[str, Any]:
    """Round 1 as the 2026-10-11 re-score leaves it (records and matrix ``r1``), and
    optionally round 2 (``r2``), each with every θ's and the baseline's record."""
    state = _before()
    state["family_matrices"] = {ROUND1_AT: copy.deepcopy(r1)}
    state["rounds"] = _rounds(r1, ROUND1_AT)
    if r2 is not None:
        state["family_matrices"][ROUND2_AT] = copy.deepcopy(r2)
        state["rounds"] += _rounds(r2, ROUND2_AT)
    return state


def _rounds(matrix: dict[str, Any], round_at: str) -> list[dict[str, Any]]:
    recs = [_record(_name(d), matrix, d) for d in sorted(matrix["b_ch"])]
    recs.append(_record("weather_v2_baseline", matrix))
    return [_at(r, round_at) for r in recs]


def _rescored(state: dict[str, Any], matrix: dict[str, Any], round_at: str) -> dict[str, Any]:
    """What the scores-only re-run writes: the round's records appended, its matrix replaced."""
    after = copy.deepcopy(state)
    after["rounds"] += _rounds(matrix, round_at)
    after["family_matrices"][round_at] = copy.deepcopy(matrix)
    return after


# ── the rule pin, on round 1's real rows ─────────────────────────────────────────────


def test_round_1_on_2498_is_exactly_the_rule(new, identity):
    failed, changed = rr.pin_to_rule(new, G2A)
    assert failed == []
    assert len(changed) == 11  # 10 clipped events + 1 by roundoff
    i = {e[0]: n for n, e in enumerate(G2A["events"])}
    assert all(e[1] == G2A["b_ch"][identity][i[e[0]]] for e in new["events"])


def test_a_rerun_on_pre_2498_code_is_not_the_rule():
    # The re-run kept the raw incumbent: b_base misses the identity row on 11 events.
    failed, _changed = rr.pin_to_rule(G2A, G2A)
    assert len(failed) == 11
    assert all("the persisted identity row" in f for f in failed)


@pytest.mark.parametrize("which", ["changed", "unchanged"])
def test_a_baseline_one_ulp_off_the_identity_row_fails(new, which):
    flip = 0 if which == "changed" else 1
    keys = [e[0] for e in new["events"]]
    moved = rr.pin_to_rule(new, G2A)[1]
    i = next(n for n, k in enumerate(keys) if (k in moved) == (flip == 0))

    def nudge(m: dict[str, Any]) -> None:
        m["events"][i][1] = math.nextafter(m["events"][i][1], 1.0)

    failed, _changed = rr.pin_to_rule(_with(new, nudge), G2A)
    assert len(failed) == 1 and failed[0].startswith(f"{keys[i]}: not the rule's change (b_base ")


def test_a_theta_row_one_ulp_off_fails(new):
    d = sorted(new["b_ch"])[2]

    def nudge(m: dict[str, Any]) -> None:
        m["b_ch"][d][5] = math.nextafter(m["b_ch"][d][5], 1.0)

    failed, _changed = rr.pin_to_rule(_with(new, nudge), G2A)
    assert len(failed) == 1 and f"θ moved: {d[:12]}" in failed[0]


def test_a_cell_count_change_fails(new):
    n = new["events"][4][2]
    failed, _changed = rr.pin_to_rule(
        _with(new, lambda m: m["events"][4].__setitem__(2, n + 1)), G2A
    )
    assert len(failed) == 1 and f"cells {n} -> {n + 1}" in failed[0]


def test_a_persisted_matrix_without_the_identity_row_fails(new, identity):
    lacking = _with(G2A, lambda m: m["b_ch"].pop(identity))
    trimmed = _with(new, lambda m: m["b_ch"].pop(identity))
    assert rr.pin_to_rule(trimmed, lacking) == (
        [f"the persisted matrix has no identity row ({identity[:12]})"],
        [],
    )


# ── the code probe: the rule refuses on a pre-#2498 scorer ───────────────────────────


def test_the_probe_passes_on_this_scorer(capsys):
    rr.probe_identity_scorer()
    assert "[rescore] guard scorer: ok (scores the incumbent through the identity θ (#2498))" in (
        capsys.readouterr().out
    )


def test_the_probe_refuses_a_raw_incumbent_scorer(monkeypatch):
    monkeypatch.setattr(
        wf, "_incumbent_brier", lambda rows: wf._brier([(r.p_yes, r.label) for r in rows])
    )
    with pytest.raises(rr.Refused, match="does not score the incumbent through the identity"):
        rr.probe_identity_scorer()


def test_the_probe_refuses_a_scorer_that_is_neither(monkeypatch):
    monkeypatch.setattr(wf, "_incumbent_brier", lambda rows: 0.5)
    with pytest.raises(rr.Refused, match=r"probe: 0\.5; identity "):
        rr.probe_identity_scorer()


def test_the_default_mode_probe_accepts_the_raw_scorer_and_pre_2498_code(monkeypatch, capsys):
    monkeypatch.setattr(
        wf, "_incumbent_brier", lambda rows: wf._brier([(r.p_yes, r.label) for r in rows])
    )
    rr.probe_raw_scorer()
    monkeypatch.delattr(wf, "_incumbent_brier")
    rr.probe_raw_scorer()
    out = capsys.readouterr().out
    assert out.count("[rescore] guard scorer: ok (scores the raw incumbent (G2a))") == 2


def test_the_default_mode_probe_refuses_this_scorer_and_a_scorer_that_is_neither(monkeypatch):
    with pytest.raises(rr.Refused, match=r"scores the incumbent through the identity θ \(#2498\)"):
        rr.probe_raw_scorer()
    monkeypatch.setattr(wf, "_incumbent_brier", lambda rows: 0.5)
    with pytest.raises(rr.Refused, match=r"probe: 0\.5; identity "):
        rr.probe_raw_scorer()


def test_the_probe_refuses_code_with_no_identity_scorer(monkeypatch):
    monkeypatch.delattr(wf, "_incumbent_brier")
    with pytest.raises(rr.Refused, match=r"no identity-scored incumbent \(pre-#2498 code\)"):
        rr.probe_identity_scorer()


def test_the_probe_event_binds_the_clip():
    # It tells the two scorers apart only because a cell is below EPS.
    from sibyl.research import weather_predictor as wp

    assert any(p < wp.EPS for p, _m, _y in rr._PROBE_EVENT)
    assert sum(1 for _p, _m, y in rr._PROBE_EVENT if y) == 1
    assert sum(p for p, _m, _y in rr._PROBE_EVENT) == pytest.approx(1.0, abs=1e-12)
    _present, _got, want, raw = rr._probe()
    assert want != raw  # what makes the probe's two halves meaningful


# ── round 1 re-scored under the rule (round 2 present), end to end ──────────────────


def test_round_1_dry_run_under_the_rule_with_round_2_present(tmp_path, capsys, new):
    run = _main(
        tmp_path, capsys, "--dry-run", *RULE, "--through", ROUND2_AT,
        before=_state(G2A, G2A), db=_db(_round1()["events"]),
    )  # fmt: skip
    assert run.rc == 0, run.err
    assert (
        f"[rescore] guard later rounds: ok (none after {ROUND2_AT} (--through; re-scoring "
        f"{ROUND1_AT}); 28 round stamps examined)"
    ) in run.out
    assert (
        "[rescore] guard scorer: ok (scores the incumbent through the identity θ (#2498))"
        in run.out
    )
    assert (
        "[rescore] guard approved change: ok (rule identity-baseline: b_base := the persisted "
        "identity row; every θ row and cell count unchanged)"
    ) in run.out
    assert "[rescore] guard oldest first: ok (no older round)" in run.out
    assert "the approved change moved 11 event(s)" in run.out
    assert (
        "DRY RUN: the re-run would record 12 θ, crit 1.9493" in run.out and "DRY RUN OK" in run.out
    )


def test_round_1_real_run_under_the_rule(tmp_path, capsys, new):
    before = _state(G2A, G2A)
    run = _main(
        tmp_path, capsys, *RULE, "--through", ROUND2_AT,
        before=before, after=_rescored(before, new, ROUND1_AT),
    )  # fmt: skip
    assert run.rc == 0, run.err
    assert "re-scored matrix 12 θ, crit 1.9493" in run.out
    assert "[rescore] OK: every θ's last record agrees with the matrix (maxstat)" in run.out


def test_a_pre_2498_child_fails_the_rule_with_the_restore(tmp_path, capsys):
    # The child kept the raw incumbent (a stale checkout): nothing matches the rule.
    before = _state(G2A, G2A)
    run = _main(
        tmp_path, capsys, *RULE, "--through", ROUND2_AT,
        before=before, after=_rescored(before, G2A, ROUND1_AT),
    )  # fmt: skip
    assert run.rc == 1
    assert "not the rule's change (b_base " in run.err and "Restore: cp " in run.err


# ── --through: the later-round guard covers the session ──────────────────────────────


def test_without_through_a_later_round_still_refuses(tmp_path, capsys):
    # CONTROL: the default is the G2b guard, unchanged.
    run = _main(tmp_path, capsys, "--dry-run", *RULE, before=_state(G2A, G2A))
    assert run.rc == 2 and f"a later round already ran ({ROUND2_AT})" in run.err


def test_a_round_after_through_refuses(tmp_path, capsys):
    state = _state(G2A, G2A)
    state["rounds"].append(_at(_record("weather_v2_baseline", G2A), "2026-10-19T06:49:40+00:00"))
    run = _main(tmp_path, capsys, "--dry-run", *RULE, "--through", ROUND2_AT, before=state)
    assert run.rc == 2
    assert f"a round after --through {ROUND2_AT} already ran (2026-10-19T06:49:40+00:00)" in run.err


@pytest.mark.parametrize("through", ["2026-10-04T00:00:00+00:00", "not-a-time"])
def test_a_through_before_the_round_or_unparseable_refuses(tmp_path, capsys, through):
    run = _main(tmp_path, capsys, "--dry-run", *RULE, "--through", through, before=_state(G2A))
    assert (
        run.rc == 2 and f"--through {through!r} is not an ISO-8601 instant at or after" in run.err
    )


# ── oldest first ─────────────────────────────────────────────────────────────────────


def test_round_2_refuses_while_round_1_is_not_under_the_rule(tmp_path, capsys):
    run = _main(
        tmp_path, capsys, "--dry-run", "--as-of", ROUND2_AT, *RULE, before=_state(G2A, G2A),
        db=_db(_round1()["events"]),
    )  # fmt: skip
    assert run.rc == 2
    assert f"REFUSED: re-score oldest first: {ROUND1_AT} is not under the rule yet" in run.err


def test_round_2_proceeds_once_round_1_is_under_the_rule(tmp_path, capsys, new):
    crit, _n = rr.matrix_crit(new, ROUND2_AT)
    run = _main(
        tmp_path, capsys, "--dry-run", "--as-of", ROUND2_AT, *RULE, "--expect-crit", f"{crit}",
        before=_state(new, G2A), db=_db(_round1()["events"]),
    )  # fmt: skip
    assert "[rescore] guard oldest first: ok (1 older round(s), all under the rule)" in run.out
    assert run.rc == 0, run.err


def test_a_round_whose_matrix_lacks_the_identity_row_is_refused(tmp_path, capsys, identity):
    lacking = _with(G2A, lambda m: m["b_ch"].pop(identity))
    run = _main(tmp_path, capsys, "--dry-run", *RULE, before=_state(lacking))
    assert run.rc == 2
    assert f"the persisted matrix at {ROUND1_AT} has no identity row ({identity[:12]})" in run.err


def test_the_rule_refuses_on_a_pre_2498_scorer_before_any_write(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(
        wf, "_incumbent_brier", lambda rows: wf._brier([(r.p_yes, r.label) for r in rows])
    )
    run = _main(tmp_path, capsys, *RULE, before=_state(G2A))
    assert run.rc == 2 and run.calls == []
    assert "does not score the incumbent through the identity" in run.err


# ── review round 1 fold ──────────────────────────────────────────────────────────────

SCORER_2498 = wf._incumbent_brier


def _raw_scorer(rows: list[Any]) -> float:
    return wf._brier([(r.p_yes, r.label) for r in rows])


def _step(tmp_path, monkeypatch, capsys, *argv, scorer, as_of=ROUND1_AT, after=None, now, db=None):
    """One runbook invocation on the ONE state file of a session (never re-written here)."""
    monkeypatch.setattr(wf, "_incumbent_brier", scorer)
    state = (tmp_path / STATE).resolve()
    calls: list[list[str]] = []

    def runner(cmd: list[str]) -> tuple[int, str]:
        calls.append(cmd)
        if after is not None:
            _write(state, after(json.loads(state.read_text())))
        return 0, OK_SUMMARY

    code = rr.main(
        ["--as-of", as_of, *argv],
        tournament=WeatherTournament(state_path=state, max_active=20),
        registry=_Registry(PERSISTED["b_ch"]),
        runner=runner,
        unit_state=lambda: LOADED,
        now=lambda: now,
        db=db,
    )
    cap = capsys.readouterr()
    return code, calls, cap.out, cap.err


def _archive(tmp_path: Path, out: str) -> Path:
    """The documented archive step: ``mv -n`` out of the state's directory, then the
    sha256 checked against the one the run printed. Never a delete."""
    (backup,) = sorted(tmp_path.glob("tournament_state_weather_venue_v3.pre-rescore-*"))
    printed = re.search(r"backed up to \S+ \(sha256 ([0-9a-f]{16})\)", out)
    assert printed is not None, out
    dest = tmp_path / "rescore-backups"
    dest.mkdir(exist_ok=True)
    subprocess.run(["mv", "-n", str(backup), f"{dest}/"], check=True)
    moved = dest / backup.name
    assert hashlib.sha256(moved.read_bytes()).hexdigest()[:16] == printed.group(1)
    assert not backup.exists()
    return moved


def test_the_whole_sun_mon_sequence_in_one_state_dir(tmp_path, capsys, monkeypatch, new, identity):
    # B1: G2b real (Sun) -> archive -> round 2 runs (Mon 06:49Z) -> R1 under the rule,
    # dry and real -> archive -> R2 under the rule, dry and real -> archive. One state
    # file throughout; each next step refuses while the last backup sits beside it.
    state = (tmp_path / STATE).resolve()
    start = _before()  # round 1 as gmk holds it today (crit 699.28)
    _write(state, start)
    start_bytes = state.read_bytes()
    sun, mon1, mon2 = (
        datetime(2026, 10, d, h, 0, tzinfo=UTC) for d, h in ((11, 17), (12, 9), (12, 10))
    )
    db = _db(_round1()["events"])

    # Sun: the deployed (raw-incumbent) scorer, the default mode, the G2a constants.
    rc, _c, out, err = _step(
        tmp_path, monkeypatch, capsys, scorer=_raw_scorer, now=sun,
        after=lambda st: _rescored(st, G2A, ROUND1_AT),
    )  # fmt: skip
    assert rc == 0, err
    b_sun = _archive(tmp_path, out)
    assert b_sun.read_bytes() == start_bytes

    # Mon 06:49Z: the weekly round 2 (G2a code) records its round.
    st = json.loads(state.read_text())
    st["rounds"] += _rounds(G2A, ROUND2_AT)
    st["family_matrices"][ROUND2_AT] = copy.deepcopy(G2A)
    _write(state, st)

    # Mon: #2498 deployed. Round 1 under the rule, dry then real.
    r1 = ["--through", ROUND2_AT, *RULE]
    rc, calls, out, err = _step(
        tmp_path, monkeypatch, capsys, *r1, "--dry-run", scorer=SCORER_2498, now=mon1, db=db
    )
    assert (rc, calls) == (0, []) and "DRY RUN OK" in out, err
    rc, _c, out_r1, err = _step(
        tmp_path, monkeypatch, capsys, *r1, scorer=SCORER_2498, now=mon1,
        after=lambda st: _rescored(st, new, ROUND1_AT),
    )  # fmt: skip
    assert rc == 0, err

    # Round 2 refuses while round 1's backup is beside the state, and names the step.
    r2 = ["--through", ROUND2_AT, *RULE]
    rc, calls, _o, err = _step(
        tmp_path, monkeypatch, capsys, *r2, "--dry-run", as_of=ROUND2_AT, scorer=SCORER_2498,
        now=mon2, db=db,
    )  # fmt: skip
    assert (rc, calls) == (2, [])
    assert "a pre-rescore backup already exists" in err and "mv -n" in err and "sha256sum" in err
    b_r1 = _archive(tmp_path, out_r1)

    crit, _n = rr.matrix_crit(new, ROUND2_AT)
    expect = ["--expect-crit", f"{crit}"]
    rc, calls, out, err = _step(
        tmp_path, monkeypatch, capsys, *r2, *expect, "--dry-run", as_of=ROUND2_AT,
        scorer=SCORER_2498, now=mon2, db=db,
    )  # fmt: skip
    assert (rc, calls) == (
        0,
        [],
    ) and "guard oldest first: ok (1 older round(s), all under the rule)" in out, err
    rc, _c, out_r2, err = _step(
        tmp_path, monkeypatch, capsys, *r2, *expect, as_of=ROUND2_AT, scorer=SCORER_2498,
        now=mon2, after=lambda st: _rescored(st, new, ROUND2_AT),
    )  # fmt: skip
    assert rc == 0, err
    b_r2 = _archive(tmp_path, out_r2)

    final = json.loads(state.read_text())
    assert rr._rule_problem(final["family_matrices"][ROUND1_AT], identity) is None
    assert rr._rule_problem(final["family_matrices"][ROUND2_AT], identity) is None
    names = sorted(p.name for p in (tmp_path / "rescore-backups").iterdir())
    assert names == sorted([b_sun.name, b_r1.name, b_r2.name])


# ── B2: oldest first reads the records AND the matrices ──────────────────────────────


@pytest.mark.parametrize(
    "spoil, why",
    [
        (lambda st, idn: st["family_matrices"].pop(ROUND1_AT), "no valid matrix"),
        (lambda st, idn: st["family_matrices"][ROUND1_AT]["b_ch"].pop(idn), "no identity row"),
        (
            lambda st, idn: (
                st["family_matrices"][ROUND1_AT]["events"][0].__setitem__(1, -0.0)
                or st["family_matrices"][ROUND1_AT]["b_ch"][idn].__setitem__(0, 0.0)
            ),
            "b_base is not the identity row at",
        ),
    ],
    ids=["records-only", "no-identity-row", "signed-zero"],
)
@pytest.mark.parametrize("dry", [True, False], ids=["dry", "real"])
def test_an_older_round_not_under_the_rule_refuses_before_any_write(
    tmp_path, capsys, new, identity, spoil, why, dry
):
    st = _state(new, G2A)
    spoil(st, identity)
    run = _main(
        tmp_path, capsys, "--as-of", ROUND2_AT, *RULE, *(["--dry-run"] if dry else []),
        before=st, db=_db(_round1()["events"]),
    )  # fmt: skip
    assert run.rc == 2 and run.calls == []
    assert f"re-score oldest first: {ROUND1_AT} is not under the rule yet ({why}" in run.err
    assert not list(tmp_path.glob("*.pre-rescore-*"))


def test_the_rule_problem_reads_bitwise_and_finite(new, identity):
    assert rr._rule_problem(new, identity) is None
    assert rr._rule_problem(None, identity) == "no valid matrix"
    assert rr._rule_problem(G2A, identity).startswith("b_base is not the identity row at ")
    nan = _with(new, lambda m: m["b_ch"][identity].__setitem__(3, float("nan")))
    assert rr._rule_problem(nan, identity) is not None


# ── B3: the probes tell an absent helper from one returning None ────────────────────


def test_a_helper_returning_none_is_refused_in_both_modes(monkeypatch):
    monkeypatch.setattr(wf, "_incumbent_brier", lambda rows: None)
    with pytest.raises(rr.Refused, match=r"probe: None"):
        rr.probe_identity_scorer()
    with pytest.raises(rr.Refused, match=r"probe: None"):
        rr.probe_raw_scorer()


def test_an_absent_helper_is_pre_2498_code(monkeypatch, capsys):
    monkeypatch.delattr(wf, "_incumbent_brier")
    rr.probe_raw_scorer()
    assert "guard scorer: ok (scores the raw incumbent (G2a))" in capsys.readouterr().out
    with pytest.raises(rr.Refused, match=r"pre-#2498 code"):
        rr.probe_identity_scorer()


@pytest.mark.parametrize("side", [-math.inf, math.inf], ids=["below", "above"])
def test_a_probe_one_ulp_off_is_refused(monkeypatch, side):
    _present, _got, want, raw = rr._probe()
    monkeypatch.setattr(wf, "_incumbent_brier", lambda rows: math.nextafter(want, side))
    with pytest.raises(rr.Refused):
        rr.probe_identity_scorer()
    monkeypatch.setattr(wf, "_incumbent_brier", lambda rows: math.nextafter(raw, side))
    with pytest.raises(rr.Refused):
        rr.probe_raw_scorer()


# ── B4: --through names a recorded round, and only under the rule ───────────────────


def test_through_needs_the_rule(tmp_path, capsys):
    run = _main(tmp_path, capsys, "--dry-run", "--through", ROUND2_AT, before=_state(G2A, G2A))
    assert run.rc == 2 and "REFUSED: --through needs --rule identity-baseline" in run.err


@pytest.mark.parametrize("through", ["2026-10-12T06:49:41+00:00", "2027-01-01T00:00:00+00:00"])
def test_through_must_be_a_recorded_round(tmp_path, capsys, through):
    run = _main(tmp_path, capsys, "--dry-run", *RULE, "--through", through, before=_state(G2A, G2A))
    assert run.rc == 2 and f"--through {through} is not a recorded round_at" in run.err


# ── SHOULD: the pin's other branches, bit for bit ───────────────────────────────────


def test_the_pin_refuses_another_event_set_or_digest_set(new, identity):
    dropped = _with(new, lambda m: (m["events"].pop(0), [r.pop(0) for r in m["b_ch"].values()]))
    assert rr.pin_to_rule(dropped, G2A)[0][0].startswith(
        "the event set changed: added [], dropped "
    )
    other = sorted(d for d in new["b_ch"] if d != identity)[0]
    renamed = _with(new, lambda m: m["b_ch"].__setitem__("f" * 64, m["b_ch"].pop(other)))
    assert rr.pin_to_rule(renamed, G2A) == (
        ["the matrix's digests are not the persisted round's"],
        [],
    )


def test_the_persisted_identity_row_one_ulp_off_fails(new, identity):
    moved = rr.pin_to_rule(new, G2A)[1]
    i = [e[0] for e in G2A["events"]].index(moved[0])
    nudged = _with(
        G2A,
        lambda m: m["b_ch"][identity].__setitem__(i, math.nextafter(m["b_ch"][identity][i], 1.0)),
    )
    failed, _changed = rr.pin_to_rule(new, nudged)
    (hit,) = [f for f in failed if f.startswith(f"{moved[0]}: not the rule's change (")]
    assert "b_base " in hit and "the persisted identity row" in hit


def test_a_cell_count_one_lower_fails(new):
    n = new["events"][4][2]
    failed, _changed = rr.pin_to_rule(
        _with(new, lambda m: m["events"][4].__setitem__(2, n - 1)), G2A
    )
    assert len(failed) == 1 and f"cells {n} -> {n - 1}" in failed[0]


def test_the_pin_tells_signed_zeros_apart(new, identity):
    # 0.0 == -0.0, but a re-score whose b_base flips a zero's sign is not the persisted
    # identity row. The identity rows agree (0.0), so only the b_base clause can fire.
    key = new["events"][0][0]
    plus = _with(G2A, lambda m: m["b_ch"][identity].__setitem__(0, 0.0))

    def rescored(b: float) -> dict[str, Any]:
        return _with(
            new,
            lambda m: (m["b_ch"][identity].__setitem__(0, 0.0), m["events"][0].__setitem__(1, b)),
        )

    failed, _changed = rr.pin_to_rule(rescored(-0.0), plus)
    assert [f for f in failed if f.startswith(f"{key}:")] == [
        f"{key}: not the rule's change (b_base -0.0, the persisted identity row 0.0)"
    ]
    assert not [f for f in rr.pin_to_rule(rescored(0.0), plus)[0] if f.startswith(f"{key}:")]


def test_the_approval_is_printed_after_the_oldest_first_check(tmp_path, capsys):
    run = _main(
        tmp_path, capsys, "--dry-run", *RULE, "--through", ROUND2_AT, before=_state(G2A, G2A),
        db=_db(_round1()["events"]),
    )  # fmt: skip
    lines = run.out.splitlines()
    first = next(i for i, ln in enumerate(lines) if ln.startswith("[rescore] guard oldest first"))
    approved = next(
        i for i, ln in enumerate(lines) if ln.startswith("[rescore] guard approved change")
    )
    assert first < approved


def test_an_older_matrix_that_does_not_parse_is_not_under_the_rule(new, identity):
    # A dict whose b_base equals the identity row bitwise, but holds a Brier outside
    # [0, 1]: parse_matrix rejects it, and so does the rule.
    def spoil(m: dict[str, Any]) -> None:
        m["events"][0][1] = 1.5
        m["b_ch"][identity][0] = 1.5

    assert rr._rule_problem(_with(new, spoil), identity) == "no valid matrix"


def test_a_helper_attribute_set_to_none_is_present_not_absent(monkeypatch):
    # Present but not callable: it is NOT pre-#2498 code, so the default mode refuses too.
    monkeypatch.setattr(wf, "_incumbent_brier", None)
    with pytest.raises(rr.Refused, match=r"probe: None"):
        rr.probe_raw_scorer()
    with pytest.raises(rr.Refused, match=r"probe: None"):
        rr.probe_identity_scorer()


def test_a_zero_whose_sign_flips_is_a_changed_event(new, identity):
    key = new["events"][0][0]
    plus = _with(
        G2A, lambda m: (m["events"][0].__setitem__(1, 0.0), m["b_ch"][identity].__setitem__(0, 0.0))
    )
    minus = _with(
        new,
        lambda m: (m["b_ch"][identity].__setitem__(0, 0.0), m["events"][0].__setitem__(1, -0.0)),
    )
    failed, changed = rr.pin_to_rule(minus, plus)
    assert key in changed  # 0.0 == -0.0, but the bit patterns differ
    assert any(f.startswith(f"{key}: not the rule's change (b_base -0.0") for f in failed)
