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
import json
import math
from typing import Any

import pytest

from sibyl.research import weather_fitness as wf

from ..research.test_weather_g2_rest_cell import FIX, ROUND1_AT, _db, _matrix, _round1
from .test_weather_rescore_round import (
    _before,
    _main,
    _name,
    _record,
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
