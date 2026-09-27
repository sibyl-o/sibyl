"""ADR-026 v1.1.1 (weather) M1-M3: the gmk probe's classifier and its pins.

``scripts/check_v111_weather.py`` reads the newest ``family_run`` row and the registry's
family, and classifies M1, M2 and M3. The scorecard pipes the file into gmk's venv, so
this checkout's classifier is the one that runs. The end-to-end case below feeds the
classifier a row produced by the REAL tournament writer, so the classifier reads the
writer's schema, not a transcription of it.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

_REPO = Path(__file__).resolve().parents[3]


def _probe() -> Any:
    spec = importlib.util.spec_from_file_location(
        "check_v111_weather", _REPO / "scripts" / "check_v111_weather.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


P = _probe()


def _member(name: str, *, digest: str | None = None, status: str = "experimental", scored: int = 3,
            eligible: int = 3, judged: dict[str, Any] | None = None,
            deactivated_at: str | None = None) -> dict[str, Any]:  # fmt: skip
    return {"name": name, "digest": digest or f"d-{name}", "status": status,
            "n_scored_rounds": scored, "eligible_runs": eligible, "judged": judged,
            "deactivated_at": deactivated_at}  # fmt: skip


AS_OF = "2026-10-12T06:42:05+00:00"


def _judged(method: str = "maxstat", n: int = 25, coverage: list[int] | None = None,
            round_at: str = AS_OF) -> dict[str, Any]:  # fmt: skip
    """The shape the paired gate writes (weather_paired_gate._round_record): judged in
    the record's own run unless ``round_at`` says otherwise."""
    return {"round_at": round_at, "method": method, "n_events": n,
            "coverage": coverage or [12, 12]}  # fmt: skip


def _facts(members: list[dict[str, Any]], *, k: int = 12, k_registry: int | None = 12,
           registry: dict[str, str] | None = None, as_of: str = AS_OF,
           newest_weekly_run: str | None = AS_OF,
           now: str | None = "2026-10-12T07:00:00+00:00") -> dict[str, Any]:  # fmt: skip
    return {
        "row": {"reason_detail": {"as_of": as_of, "k": k, "family": members}},
        "registry": registry
        if registry is not None
        else {m["digest"]: m["status"] for m in members},
        "k_registry": k_registry,
        "newest_weekly_run": newest_weekly_run,
        "now": now,
    }


# ── the pins ─────────────────────────────────────────────────────────────────────────


def test_the_pinned_bar_is_bar_v3_and_its_spec_is_the_maxstat_bootstrap_t():
    from sibyl.research.tournament import WEATHER_PROMOTION_BAR_V3
    from sibyl.research.weather_paired_gate import PAIRED_GATE_V1

    assert P.PINNED_BAR_VERSION == WEATHER_PROMOTION_BAR_V3.version
    assert P.PINNED_BAR_DIGEST == WEATHER_PROMOTION_BAR_V3.digest()
    assert WEATHER_PROMOTION_BAR_V3.paired_gate.startswith(
        f"paired-gate-v1:{PAIRED_GATE_V1.digest()}"
    )
    assert PAIRED_GATE_V1.multiplicity == "maxstat_bootstrap_t_joint"


# ── classify: reads that fail, and a run that has not happened ────────────────────────


def test_a_read_failure_is_skip_never_fail():
    out = P.classify({"error": "OperationalError: no route"})
    assert {v["status"] for v in out.values()} == {"SKIP"}


def test_no_run_record_yet_is_fail_pending_naming_the_first_run():
    out = P.classify({"row": None, "registry": {}, "k_registry": 12})
    assert {out[m]["status"] for m in ("m1", "m2", "m3")} == {"FAIL"}
    assert out["m4"]["status"] == "SKIP", "no M4 facts were read"
    assert "2026-10-12" in out["m1"]["detail"]


# ── M1 ───────────────────────────────────────────────────────────────────────────────


def test_m1_passes_with_one_judged_theta():
    out = P.classify(_facts([_member("a", judged=_judged()), _member("b")]))
    assert out["m1"]["status"] == "PASS" and "1 of 2" in out["m1"]["detail"]


def test_m1_fails_when_a_registry_digest_is_missing_from_the_run():
    members = [_member("a", judged=_judged())]
    out = P.classify(_facts(members, registry={"d-a": "experimental", "d-ghost": "experimental"}))
    assert out["m1"]["status"] == "FAIL" and "d-ghost" in out["m1"]["detail"]


@pytest.mark.parametrize(
    ("eligible", "scored", "status", "text"),
    [
        (1, 0, "PASS", "not yet judged"),
        (2, 0, "FAIL", "never scored in ≥2"),
        (2, 1, "PASS", None),
        (0, 0, "PASS", "not yet judged"),
    ],  # fmt: skip
    ids=["1-run-pending", "2-runs-unscored-fails", "2-runs-scored-ok", "0-runs-pending"],
)
def test_m1_the_never_scored_boundary_is_two_completed_eligible_runs(eligible, scored, status,
                                                                     text):  # fmt: skip
    """tau's pins, two-sided: 1 run → not yet judged; 2 runs with 0 scored → FAIL; 2 runs
    with 1 scored → no FAIL."""
    out = P.classify(
        _facts([_member("a", judged=_judged()), _member("z", scored=scored, eligible=eligible)])
    )
    assert out["m1"]["status"] == status, out["m1"]
    if text:
        assert text in out["m1"]["detail"] and "z" in out["m1"]["detail"]
    else:
        assert "z" not in out["m1"]["detail"].split("judged (")[0]


@pytest.mark.parametrize("status", ["experimental", "shadow_production", "production"])
def test_m1_counts_a_never_scored_theta_in_any_live_status(status):
    """Live = not retired: a registered θ, or one already promoted."""
    out = P.classify(_facts([_member("a", judged=_judged()),
                             _member("z", status=status, scored=0, eligible=3)]))  # fmt: skip
    assert out["m1"]["status"] == "FAIL" and "z" in out["m1"]["detail"]


RETIRED_AT = "2026-10-06T00:00:00+00:00"


@pytest.mark.parametrize(
    ("eligible", "status"),
    [(1, "PASS"), (2, "FAIL"), (9, "FAIL")],
    ids=["before-2", "at-2", "long"],
)
def test_m1_a_retired_never_scored_theta_latches_once_it_completed_two_runs(eligible, status):
    """tau (2026-09-27): retirement is not an escape hatch. Retired BEFORE completing 2
    eligible runs, never scored: not yet judged. Completed 2 or more with zero scored:
    FAIL, retired or not (the writer stops its clock at retirement)."""
    out = P.classify(_facts([_member("a", judged=_judged()),
                             _member("r", status="deprecated", scored=0, eligible=eligible,
                                     deactivated_at=RETIRED_AT)]))  # fmt: skip
    assert out["m1"]["status"] == status and "r" in out["m1"]["detail"], out["m1"]


def test_m1_a_retired_row_with_no_retirement_time_is_counted_strictly_and_named():
    out = P.classify(_facts([_member("a", judged=_judged()),
                             _member("r", status="deprecated", scored=0, eligible=3)]))  # fmt: skip
    assert out["m1"]["status"] == "FAIL"
    assert "retirement time unknown (clock run to as_of): r" in out["m1"]["detail"]


def test_m1_passes_on_a_bonferroni_judgement_alone():
    """A Bonferroni fallback (an incomplete matrix) is still a multiple-testing-corrected
    judgement for M1; M2 is where max-stat is required."""
    out = P.classify(_facts([_member("a", judged=_judged(method="bonferroni"))]))
    assert out["m1"]["status"] == "PASS" and out["m2"]["status"] == "FAIL"


@pytest.mark.parametrize("method", ["none", None])
def test_m1_fails_when_no_theta_was_judged_by_a_bound(method):
    """A judged record with method 'none' (ROUND_TOO_SMALL, FAMILY_COUNT_UNREADABLE) is
    not a judgement; neither is no record."""
    judged = None if method is None else _judged(method="none")
    out = P.classify(_facts([_member("a", judged=judged)]))
    assert out["m1"]["status"] == "FAIL"


# ── M2 ───────────────────────────────────────────────────────────────────────────────


def test_m2_passes_on_kk_coverage_by_maxstat_on_ten_events():
    out = P.classify(_facts([_member("a", judged=_judged(n=10))]))
    assert out["m2"]["status"] == "PASS"


def test_m2s_floor_is_g2s_own_per_round_floor():
    """tau's revised ruling (2026-09-27): N₂ = 10 paired events, G2's pre-registered
    per-round floor."""
    from sibyl.research.weather_paired_gate import PAIRED_GATE_V1

    assert P.M2_MIN_EVENTS == PAIRED_GATE_V1.min_events_per_round == 10


@pytest.mark.parametrize(
    "judged",
    [_judged(n=9), _judged(method="bonferroni"), _judged(coverage=[11, 12])],
    ids=["nine-events", "bonferroni", "partial-coverage"],
)
def test_m2_fails_short_of_any_input(judged):
    out = P.classify(_facts([_member("a", judged=judged)]))
    assert out["m2"]["status"] == "FAIL"


# ── M3 ───────────────────────────────────────────────────────────────────────────────


def test_m3_passes_when_the_verdicts_k_is_the_registrys_and_at_least_twelve():
    assert P.classify(_facts([_member("a", judged=_judged())]))["m3"]["status"] == "PASS"


@pytest.mark.parametrize(
    ("k", "k_registry"), [(12, 13), (11, 11)], ids=["mismatch", "below-budget"]
)
def test_m3_fails_on_a_k_mismatch_or_below_the_budget(k, k_registry):
    out = P.classify(
        _facts([_member("a", judged=_judged(coverage=[k, k]))], k=k, k_registry=k_registry)
    )
    assert out["m3"]["status"] == "FAIL"


def test_m3_skips_when_the_registry_cannot_be_read():
    assert (
        P.classify(_facts([_member("a", judged=_judged())], k_registry=None))["m3"]["status"]
        == "SKIP"
    )


# ── end to end: the classifier reads the REAL writer's row ───────────────────────────


def test_the_classifier_reads_a_row_the_tournament_actually_wrote(tmp_path, monkeypatch):
    """A v3 run through the real tournament path writes the family_run row; the
    classifier reads it as written: M1 and M2 PASS (one θ judged by max-stat on K/K = 1/1,
    25 events), and M3 FAILs only on the budget (this family has K=1, not 12)."""
    import sibyl.research.verdicts as V
    from sibyl.research import weather_predictor as wp

    from ..research.test_weather_paired_gate import _decide, _good25, _v3_tour

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw) or 1)
    _, t, reg, _ = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    t.run_as_of = max(t.state.family_matrices)
    _decide(t, reg)
    (run,) = [r for r in rows if r["subject_kind"] == "family_run"]
    assert run["bar"]["bar_digest"] == P.PINNED_BAR_DIGEST
    registry = {
        (e.metrics or {}).get("config_hash"): e.status for e in wp._family_rows(reg).values()
    }
    out = P.classify({"row": {"reason_detail": run["reason_detail"], "bar": run["bar"]},
                      "registry": registry, "k_registry": wp.family_trial_count(reg),
                      "newest_weekly_run": run["reason_detail"]["as_of"],
                      "now": run["reason_detail"]["as_of"]})  # fmt: skip
    assert out["m1"]["status"] == "PASS", out
    assert out["m2"]["status"] == "PASS", out
    assert out["m3"]["status"] == "FAIL" and "≥12" in out["m3"]["detail"]


def test_a_live_never_scored_theta_in_a_real_run_fails_m1_and_a_retired_one_does_not(
    tmp_path, monkeypatch
):
    """Through the REAL writer and the real retire path: B is registered and live but
    never scores (3 eligible runs), C never scores and is retired. M1 FAILs naming B,
    and C is not counted: tau's clock counts only runs while a θ is registered and
    active, and a θ retired before scoring is not a FAIL. Family rows are registered
    ``experimental`` and retired ``deprecated``; no row is ever ``active``."""
    import sibyl.research.verdicts as V
    from sibyl.research import weather_predictor as wp

    from ..research.test_weather_paired_gate import _decide, _good25, _v3_tour

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw) or 1)
    A, B, C = (0.5, 0.5), (0.25, 0.75), (2 / 3, 1 / 3)
    _, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {A: _good25(), B: _good25(), C: _good25()},
                                weeks={B: set(), C: set()})  # fmt: skip
    t.deactivate_challenger(specs[C].name, reason="test: retired", registry=reg)
    t.run_as_of = max(t.state.family_matrices)
    _decide(t, reg)
    (run,) = [r for r in rows if r["subject_kind"] == "family_run"]
    registry = {
        (e.metrics or {}).get("config_hash"): e.status for e in wp._family_rows(reg).values()
    }
    out = P.classify({"row": {"reason_detail": run["reason_detail"], "bar": run["bar"]},
                      "registry": registry, "k_registry": wp.family_trial_count(reg),
                      "newest_weekly_run": run["reason_detail"]["as_of"],
                      "now": run["reason_detail"]["as_of"]})  # fmt: skip
    detail = out["m1"]["detail"]
    assert out["m1"]["status"] == "FAIL", out["m1"]
    failed, _, pending = detail.partition("; not yet judged")
    assert specs[B].name in failed and specs[C].name not in failed, detail
    assert specs[C].name in pending, "retired before any eligible run: not yet judged"


def test_f1_a_theta_that_fails_closed_every_week_fails_m1(tmp_path, monkeypatch):
    """The defect class M1(ii) exists for, in the shape production records it: an ic=None
    round each week. Through the real writer and the real classifier: FAIL, naming it."""
    import sibyl.research.verdicts as V
    from sibyl.research import weather_predictor as wp
    from sibyl.research.tournament import RoundResult

    from ..research.test_weather_paired_gate import _decide, _good25, _v3_tour

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw) or 1)
    A, B = (0.5, 0.5), (0.25, 0.75)
    _, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {A: _good25(), B: _good25()},
                                weeks={B: set()})  # fmt: skip
    for at in sorted({r["round_at"] for r in t.state.rounds}):
        t.record_round(RoundResult(specs[B].name, at, None, 0, 0, notes="FAIL-CLOSED"))
    t.run_as_of = max(t.state.family_matrices)
    _decide(t, reg)
    (run,) = [r for r in rows if r["subject_kind"] == "family_run"]
    registry = {
        (e.metrics or {}).get("config_hash"): e.status for e in wp._family_rows(reg).values()
    }
    out = P.classify({"row": {"reason_detail": run["reason_detail"], "bar": run["bar"]},
                      "registry": registry, "k_registry": wp.family_trial_count(reg),
                      "newest_weekly_run": run["reason_detail"]["as_of"],
                      "now": run["reason_detail"]["as_of"]})  # fmt: skip
    assert out["m1"]["status"] == "FAIL" and specs[B].name in out["m1"]["detail"], out["m1"]


def test_a_theta_retired_after_two_unscored_runs_still_fails_m1(tmp_path, monkeypatch):
    """The latch through the real writer: C never scores and is retired only AFTER the
    tour's runs, so its clock covers them. M1 FAILs naming C."""
    from datetime import timedelta

    import sibyl.research.verdicts as V
    from sibyl.research import weather_predictor as wp

    from ..research.test_weather_challenger import REG
    from ..research.test_weather_paired_gate import _decide, _good25, _v3_tour

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw) or 1)
    A, C = (0.5, 0.5), (2 / 3, 1 / 3)
    _, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {A: _good25(), C: _good25()},
                                weeks={C: set()})  # fmt: skip
    monkeypatch.setattr(wp, "_utcnow", lambda: REG + timedelta(days=60))  # after every run
    t.deactivate_challenger(specs[C].name, reason="test: retired late", registry=reg)
    t.run_as_of = max(t.state.family_matrices)
    _decide(t, reg)
    (run,) = [r for r in rows if r["subject_kind"] == "family_run"]
    member = {m["name"]: m for m in run["reason_detail"]["family"]}[specs[C].name]
    assert member["status"] == "deprecated" and member["eligible_runs"] == 3
    registry = {
        (e.metrics or {}).get("config_hash"): e.status for e in wp._family_rows(reg).values()
    }
    out = P.classify({"row": {"reason_detail": run["reason_detail"], "bar": run["bar"]},
                      "registry": registry, "k_registry": wp.family_trial_count(reg),
                      "newest_weekly_run": run["reason_detail"]["as_of"],
                      "now": run["reason_detail"]["as_of"]})  # fmt: skip
    assert out["m1"]["status"] == "FAIL" and specs[C].name in out["m1"]["detail"], out["m1"]


# ── gather ───────────────────────────────────────────────────────────────────────────


# ── PR-A round 1 (tau's adjudication, 2026-09-27) ────────────────────────────────────


def test_f2_a_record_older_than_the_newest_weekly_run_fails_as_missing():
    """The newest record must BE the newest weekly run's. A failed or skipped write leaves
    an older record standing; reading it as current would pass on last week's verdict."""
    late = _facts([_member("a", judged=_judged())], newest_weekly_run="2026-10-19T06:42:07+00:00")
    out = P.classify(late)
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL", out[m]
        assert "record missing for the newest weekly run" in out[m]["detail"]
    assert P.classify(_facts([_member("a", judged=_judged())]))["m1"]["status"] == "PASS"


def test_f2_the_same_instant_in_another_offset_is_the_same_run():
    facts = _facts([_member("a", judged=_judged())], newest_weekly_run="2026-10-12T02:42:05-04:00")
    assert P.classify(facts)["m1"]["status"] == "PASS"


@pytest.mark.parametrize(
    ("now", "status"),
    [("2026-10-20T06:42:04+00:00", "PASS"), ("2026-10-20T06:42:06+00:00", "FAIL")],
    ids=["within-8d", "past-8d"],
)
def test_f2_with_no_readable_weekly_round_the_record_must_be_under_eight_days_old(now, status):
    """Fallback when the baseline's rounds cannot be read: a weekly run plus a day's slack."""
    facts = _facts([_member("a", judged=_judged())], newest_weekly_run=None, now=now)
    out = P.classify(facts)
    assert out["m1"]["status"] == status, out["m1"]
    if status == "FAIL":
        assert out["m1"]["detail"].startswith("weekly runs stopped (newest record ")


def test_f2_no_freshness_reference_at_all_is_a_named_fail():
    """Round 4 (ruling 3): no clock is a named FAIL, no longer SKIP."""
    facts = _facts([_member("a", judged=_judged())], newest_weekly_run=None, now=None)
    out = P.classify(facts)
    assert {out[m]["status"] for m in ("m1", "m2", "m3")} == {"FAIL"}
    assert "no readable clock" in out["m1"]["detail"]


def test_n1_a_judgement_from_an_earlier_run_is_not_this_runs():
    """judged is G2's judgement of the θ's newest RECORDED round. A θ whose scorer raised
    this run keeps last week's; it was not judged in this run."""
    old = _judged(round_at="2026-10-05T06:42:03+00:00")
    out = P.classify(_facts([_member("a", judged=old)]))
    assert out["m1"]["status"] == "FAIL" and "judged in an earlier run: a" in out["m1"]["detail"]
    assert out["m2"]["status"] == "FAIL"
    same = _judged(round_at="2026-10-12T02:42:05-04:00")  # the run's instant, another offset
    assert P.classify(_facts([_member("a", judged=same)]))["m1"]["status"] == "PASS"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("n_scored_rounds", None),
        ("n_scored_rounds", "0"),
        ("n_scored_rounds", True),
        ("eligible_runs", None),
        ("eligible_runs", 2.0),
        ("n_scored_rounds", "absent"),
    ],  # fmt: skip
)
def test_f3_a_missing_or_non_int_count_is_a_named_fail(field, value):
    member = _member("z", scored=0, eligible=3)
    if value == "absent":
        del member[field]
    else:
        member[field] = value
    out = P.classify(_facts([_member("a", judged=_judged()), member]))
    assert out["m1"]["status"] == "FAIL" and "corrupt family_run record" in out["m1"]["detail"]
    assert field in out["m1"]["detail"]


def test_f6_an_empty_registered_family_fails_m1():
    out = P.classify(_facts([_member("a", judged=_judged())], registry={}))
    assert out["m1"]["status"] == "FAIL" and "no registered family θ" in out["m1"]["detail"]


@pytest.mark.parametrize(
    "mangle",
    [
        lambda d: d.update(family="not a list"),
        lambda d: d.update(family=7),
        lambda d: d.update(family=["not a dict"]),
        lambda d: d["family"][0].update(judged=["a", "list"]),
        lambda d: d["family"][0]["judged"].update(n_events="25"),
        lambda d: d["family"][0]["judged"].update(coverage=[12]),
        lambda d: d.update(k="12"),
        lambda d: d.update(as_of="yesterday"),
    ],
    ids=[
        "family-str",
        "family-int",
        "member-str",
        "judged-list",
        "n_events-str",
        "coverage-short",
        "k-str",
        "as_of-unparsed",
    ],  # fmt: skip
)
def test_f9_a_corrupt_record_is_a_named_fail_never_a_raise(mangle):
    facts = _facts([_member("a", judged=_judged())])
    mangle(facts["row"]["reason_detail"])
    out = P.classify(facts)
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL" and "corrupt family_run record" in out[m]["detail"]


def test_f4_a_theta_that_scores_after_two_empty_runs_clears_ii():
    """tau's ruling (2026-09-27): (ii) is present tense, and its latch is about
    RETIREMENT. A non-retired θ that scores later clears (ii); only retirement latches."""
    out = P.classify(_facts([_member("a", judged=_judged()), _member("z", scored=1, eligible=4)]))
    assert out["m1"]["status"] == "PASS"


# ── PR-A round 3 (tau, 2026-09-27) ───────────────────────────────────────────────────


def test_r3_a_refused_run_fails_as_refused_never_reads_the_previous_run(tmp_path, monkeypatch):
    """The verify's F2×F5 composition, through the real writer: run 2 is recorded; run 3
    is refused (no baseline round) and writes a tombstone. The newest record by as_of is
    the tombstone, and M1-M3 FAIL naming the refusal, never run 2's PASS."""
    from datetime import datetime, timedelta

    import sibyl.research.verdicts as V
    from sibyl.research import weather_predictor as wp

    from ..research.test_weather_paired_gate import _decide, _good25, _v3_tour

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw) or 1)
    _, t, reg, _ = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    newest = max(t.state.family_matrices)
    t.run_as_of = newest
    _decide(t, reg)
    t.run_as_of = (datetime.fromisoformat(newest) + timedelta(days=7)).isoformat()  # no baseline
    _decide(t, reg)
    runs = [r for r in rows if r["subject_kind"] == "family_run"]
    assert len(runs) == 2
    latest = max(runs, key=lambda r: datetime.fromisoformat(r["reason_detail"]["as_of"]))
    registry = {
        (e.metrics or {}).get("config_hash"): e.status for e in wp._family_rows(reg).values()
    }
    now = (datetime.fromisoformat(newest) + timedelta(days=7, hours=1)).isoformat()
    out = P.classify({"row": {"reason_detail": latest["reason_detail"], "bar": latest["bar"]},
                      "registry": registry, "k_registry": wp.family_trial_count(reg),
                      "newest_weekly_run": newest, "now": now})  # fmt: skip
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL" and "refused" in out[m]["detail"], out[m]
        assert "no baseline round" in out[m]["detail"]


@pytest.mark.parametrize(
    ("now", "status"),
    [("2026-10-20T06:42:04+00:00", "PASS"), ("2026-10-20T06:42:06+00:00", "FAIL")],
    ids=["under-8d", "over-8d"],
)
def test_r3_a_stalled_timer_fails_even_with_an_old_readable_weekly_round(now, status):
    """The absolute age limit applies ALWAYS: the newest weekly round readable but as old
    as the record (the timer stopped) is no alibi after 8 days."""
    out = P.classify(_facts([_member("a", judged=_judged())], newest_weekly_run=AS_OF, now=now))
    assert out["m1"]["status"] == status, out["m1"]
    if status == "FAIL":
        assert "weekly runs stopped (newest record " in out["m1"]["detail"]


@pytest.mark.parametrize(
    ("now", "status"),
    [("2026-10-12T05:42:06+00:00", "PASS"), ("2026-10-12T05:42:04+00:00", "FAIL")],
    ids=["within-1h", "over-1h-ahead"],
)
def test_r3_a_future_as_of_is_corrupt(now, status):
    out = P.classify(_facts([_member("a", judged=_judged())], now=now))
    assert out["m1"]["status"] == status, out["m1"]
    if status == "FAIL":
        assert "corrupt family_run record" in out["m1"]["detail"]
        assert "future" in out["m1"]["detail"]


@pytest.mark.parametrize(
    "mangle",
    [
        lambda d: d["family"][0].update(n_scored_rounds=-1),
        lambda d: d["family"][0].update(eligible_runs=-3),
        lambda d: d["family"][0]["judged"].update(coverage=[12.0, 12.0]),
        lambda d: d["family"][0]["judged"].update(coverage=[True, 12]),
        lambda d: d["family"][0].update(digest=["a", "list"]),
        lambda d: d["family"][0].update(name=7),
    ],
    ids=[
        "negative-scored",
        "negative-eligible",
        "float-coverage",
        "bool-coverage",
        "list-digest",
        "int-name",
    ],  # fmt: skip
)
def test_r3_stricter_shapes_are_named_corrupt_fails_never_a_raise(mangle):
    facts = _facts([_member("a", judged=_judged())])
    mangle(facts["row"]["reason_detail"])
    out = P.classify(facts)
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL" and "corrupt family_run record" in out[m]["detail"]


def test_r3_newest_weekly_run_reads_a_real_tournament(tmp_path, monkeypatch):
    """Not a stub: the real function over a real WeatherTournament's state."""
    from sibyl.research import tournament_registry as tr

    from ..research.test_weather_paired_gate import _good25, _v3_tour

    _, t, _, _ = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    monkeypatch.setattr(tr, "get_tournament_or_none", lambda d: t)
    base = [
        r["round_at"]
        for r in t.state.rounds
        if t._is_baseline(r["challenger_name"], t.state.challengers[r["challenger_name"]])
    ]
    assert P._newest_weekly_run() == max(base)


class _Db:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def fetch_all(self, sql, params=()):
        self.sql.append((sql, params))
        return self.rows if "family_run" in sql else []


def _stub_reads(monkeypatch, rows, *, newest=AS_OF):
    import sibyl.db as sdb
    from sibyl.models import registry as mr
    from sibyl.research import weather_predictor as wp

    db = _Db(rows)
    monkeypatch.setattr(sdb.SibylDatabase, "from_env", classmethod(lambda cls: db))
    monkeypatch.setattr(mr, "ModelRegistry", lambda *a, **k: object())
    row = type("E", (), {"metrics": {"config_hash": "d-a"}, "status": "experimental"})()
    monkeypatch.setattr(wp, "_family_rows", lambda reg: {"a": row})
    monkeypatch.setattr(wp, "family_trial_count", lambda reg: 12)
    monkeypatch.setattr(P, "_newest_weekly_run", lambda: newest)
    from datetime import datetime, timedelta

    monkeypatch.setattr(P, "_now", lambda: datetime.fromisoformat(AS_OF) + timedelta(hours=1))
    return db


def test_f10_gather_reads_real_shaped_rows_and_picks_the_newest_run(monkeypatch):
    """A driver returns tuples, maybe jsonb as TEXT. gather picks the newest run by as_of
    in Python (round 4), not by the order the rows arrive in."""
    import json

    newest = {"as_of": AS_OF, "k": 12, "family": [_member("a", judged=_judged())]}
    older = {"as_of": "2026-10-05T06:42:03+00:00", "k": 12, "family": []}
    bar = {"bar_digest": P.PINNED_BAR_DIGEST}
    rows = [(12, "no_promotion", "object", older, bar, "2026-10-13 09:00:00+00", "k2"),
            (10, "no_promotion", "object", json.dumps(newest), bar,
             "2026-10-12 06:50:00+00", "k1")]  # fmt: skip
    db = _stub_reads(monkeypatch, rows)
    facts = P.gather()
    assert facts["row"]["reason_detail"] == newest and facts["row"]["bar"] == bar
    assert facts["row"]["verdict_id"] == 10 and facts["corrupt_row"] is None
    assert facts["newest_weekly_run"] == AS_OF and facts["now"]
    assert P.classify(facts)["m1"]["status"] == "PASS"
    assert "written_by = 'auto:tournament'" in db.sql[0][0]


def test_f7_gather_appends_the_read_only_guc_to_a_preset_pgoptions(monkeypatch):
    import os

    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=5000")
    _stub_reads(monkeypatch, [])
    P.gather()
    assert (
        os.environ["PGOPTIONS"] == "-c statement_timeout=5000 -c default_transaction_read_only=on"
    )


def test_gather_reads_read_only_and_turns_any_fault_into_an_error(monkeypatch):
    import sibyl.db as sdb

    monkeypatch.delenv("PGOPTIONS", raising=False)

    def boom(cls: Any) -> Any:
        raise RuntimeError("no database")

    monkeypatch.setattr(sdb.SibylDatabase, "from_env", classmethod(boom))
    facts = P.gather()
    assert facts == {"error": "RuntimeError: no database"}
    import os

    assert os.environ["PGOPTIONS"] == "-c default_transaction_read_only=on"


# ── PR-A round 4 (tau's rulings on the round-3 delta panel, 2026-09-29) ──────────────


_AUTO: Any = object()


def _jsonb_typeof(v: Any) -> str:
    """What Postgres' jsonb_typeof reports for the value a decoding driver returns."""
    for kinds, name in (((dict,), "object"), ((list,), "array"), ((bool,), "boolean"),
                        ((int, float), "number"), ((str,), "string")):  # fmt: skip
        if isinstance(v, kinds):
            return name
    return "null"


def _db_row(verdict_id: int, detail: Any, *, typeof: Any = _AUTO, code: str = "no_promotion"):
    """One row as the probe's SQL returns it: verdict_id, reason_code,
    jsonb_typeof(reason_detail), reason_detail, bar, decided_at, idempotency_key. The type
    is the database's, from the value (round 6), unless a case sets it."""
    kind = _jsonb_typeof(detail) if typeof is _AUTO else typeof
    return (verdict_id, code, kind, detail, {"bar_digest": P.PINNED_BAR_DIGEST},
            "2026-10-12 06:50:00+00", f"k{verdict_id}")  # fmt: skip


def _good_detail(as_of: str = AS_OF) -> dict[str, Any]:
    return {"as_of": as_of, "k": 12, "family": [_member("a", judged=_judged(round_at=as_of))]}


def test_r4_the_sql_casts_nothing_and_the_order_is_decided_in_python(monkeypatch):
    """Ruling 1: no cast in SQL (a cast either aborts the read or, guarded, sorts a
    malformed row away). The WHERE-matched rows come back with as_of as text."""
    db = _stub_reads(monkeypatch, [_db_row(10, _good_detail())])
    P.gather()
    sql = db.sql[0][0]
    assert "::" not in sql and "ORDER BY" in sql and "LIMIT" not in sql
    assert "verdict_id" in sql and "reason_code" in sql
    # round 6: the database's JSON type travels with the row; no as_of is read in SQL
    assert "jsonb_typeof(reason_detail)" in sql and "->>'as_of'" not in sql
    assert "written_by = 'auto:tournament'" in sql


@pytest.mark.parametrize("newest", [AS_OF, None], ids=["weekly-readable", "weekly-unreadable"])
def test_r4_a_malformed_newest_write_is_a_named_fail_never_the_previous_run(monkeypatch, newest):
    """GLM F-1 / OpenAI #1: run N wrote a malformed as_of, run N-1's record is valid and
    fresh. Reading N-1 would PASS on last week's verdict; the probe names N instead."""
    prev = _good_detail("2026-10-12T06:42:05+00:00")
    rows = [_db_row(11, {"as_of": "not-a-date", "k": 12, "family": []}), _db_row(10, prev)]
    _stub_reads(monkeypatch, rows, newest=newest)
    out = P.classify(P.gather())
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL", out[m]
        assert "corrupt family_run record" in out[m]["detail"]
        assert "verdict 11" in out[m]["detail"] and "not-a-date" in out[m]["detail"]
        assert "verdict 10" in out[m]["detail"]


@pytest.mark.parametrize(
    "bad",
    ["2026-02-30T00:00:00+00:00", "9999-12-31T23:59:59-05:00", None],
    ids=["feb-30", "overflow", "no-as_of"],
)
def test_r4_an_unparseable_only_row_is_a_named_fail_never_a_skip(monkeypatch, bad):
    detail = {"as_of": bad, "k": 12, "family": [_member("a", judged=_judged())]}
    _stub_reads(monkeypatch, [_db_row(10, detail)])
    out = P.classify(P.gather())
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL", out[m]
        assert "corrupt family_run record" in out[m]["detail"] and "verdict 10" in out[m]["detail"]


def test_r4_an_older_malformed_row_is_history_and_the_newest_valid_run_stands(monkeypatch):
    """Control: a malformed row written BEFORE the newest valid record is not this run."""
    rows = [_db_row(11, _good_detail()), _db_row(9, {"as_of": "not-a-date"})]
    _stub_reads(monkeypatch, rows)
    assert P.classify(P.gather())["m1"]["status"] == "PASS"


def test_r4_python_orders_by_as_of_then_verdict_id(monkeypatch):
    """The newest run by as_of wins over a later write of an older run; on one as_of
    the later write wins."""
    older = _good_detail("2026-10-05T06:42:03+00:00")
    newest = _good_detail()
    rerun = _good_detail()  # a later write of the same run (the writer's canonical stamp)
    picked = P.pick_run([_db_row(12, older), _db_row(10, newest)])
    assert picked["row"]["verdict_id"] == 10 and picked["corrupt_row"] is None
    assert P.pick_run([_db_row(10, newest), _db_row(11, rerun)])["row"]["verdict_id"] == 11
    assert P.pick_run([]) == {"row": None, "corrupt_row": None}


def _two(second: dict[str, Any]) -> dict[str, Any]:
    """A valid member ALONGSIDE the one under test: corruption must never hide behind a
    good member (OpenAI #3)."""
    return _facts([_member("a", judged=_judged()), second])


@pytest.mark.parametrize(
    "member",
    [
        _member("b", judged=_judged(n=-1)),
        _member("b", judged=_judged(coverage=[None, None])),
        _member("b", judged=_judged(coverage=[None, 12])),
        _member("b", judged=_judged(coverage=[12, None])),
        _member("b", judged=_judged(method="bonferroni", coverage=[12, None])),
        _member("b", judged=_judged(method="unknown", coverage=[None, 12])),
    ],
    ids=[
        "negative-n_events",
        "maxstat-none-none",
        "maxstat-none-k",
        "maxstat-n-none",
        "bonferroni-k-none",
        "unknown-method-none",
    ],  # fmt: skip
)
def test_r4_a_corrupt_member_beside_a_valid_one_is_a_named_fail(member):
    """Each case was red on round 3. The round-3 bonferroni [None, -1] case is a control
    and lives in test_r5_control_a_negative_bonferroni_k_was_already_corrupt_in_round_3."""
    out = P.classify(_two(member))
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL" and "corrupt family_run record" in out[m]["detail"]
        assert "family[1] (b)" in out[m]["detail"], out[m]


@pytest.mark.parametrize(
    "member",
    [
        _member("b", judged=_judged(method="bonferroni", coverage=[None, 12])),
        _member("b", judged=_judged(method="none", coverage=[None, None])),
        _member("b", judged=_judged(method="none", coverage=[None, 12])),
        _member("b", judged=_judged(n=0, method="none", coverage=[None, 12])),
    ],
    ids=["bonferroni-no-matrix", "none-k-unreadable", "none-too-small", "none-zero-events"],
)
def test_r4_the_writers_own_none_coverage_is_not_corrupt(member):
    """weather_paired_gate._round_record writes coverage [n_digests, k]: n_digests is None
    with no family matrix (methods "none" and "bonferroni"), k is None only when K was
    unreadable (method "none"). Those are the writer's records."""
    out = P.classify(_two(member))
    assert out["m1"]["status"] == "PASS" and out["m2"]["status"] == "PASS", out


def test_r4_a_negative_k_is_a_named_corrupt_fail():
    out = P.classify(_facts([_member("a", judged=_judged())], k=-1, k_registry=-1))
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL" and "corrupt family_run record" in out[m]["detail"]


@pytest.mark.parametrize("where", ["as_of", "round_at"], ids=["record-as_of", "judged-round_at"])
def test_r4_an_overflowing_timestamp_is_a_named_corrupt_fail_never_a_raise(where):
    huge = "9999-12-31T23:59:59-05:00"
    facts = _facts([_member("a", judged=_judged(round_at=huge if where == "round_at" else AS_OF))],
                   as_of=huge if where == "as_of" else AS_OF)  # fmt: skip
    out = P.classify(facts)
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL" and "corrupt family_run record" in out[m]["detail"]


@pytest.mark.parametrize("now", [None, "not-a-clock", "0001-01-01T00:00:00+01:00"])
def test_r4_no_readable_clock_is_a_named_fail(now):
    """Ruling 3: a classifier contract. gather() always supplies now, but classify must
    not skip both age guards without one."""
    out = P.classify(_facts([_member("a", judged=_judged())], now=now))
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL" and "no readable clock" in out[m]["detail"], out[m]


_PASS_FAMILY = [_member("a", judged=_judged())]


@pytest.mark.parametrize("code", ["refused:no_baseline_round", "refused:no_baseline_challenger"])
def test_r4_a_tombstone_is_a_fail_for_either_refusal_code(code):
    """Ruling 4: sibyl-0c's round refusal writes the second code; it flows through with no
    probe change."""
    reason = code.split(":", 1)[1]
    facts = _facts(_PASS_FAMILY)
    facts["row"] = {"reason_code": code,
                    "reason_detail": {"as_of": AS_OF, "refused": reason, "detail": "why"}}  # fmt: skip
    out = P.classify(facts)
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL", out[m]
        assert f"refused: {reason.replace('_', ' ')}" in out[m]["detail"]


@pytest.mark.parametrize(
    ("code", "extra"),
    [
        ("no_promotion", {"refused": ""}),
        ("no_promotion", {"refused": None}),
        ("refused:no_baseline_round", {}),
        ("refused:", {}),
    ],
    ids=["empty-refused-key", "null-refused-key", "code-only", "bare-prefix"],
)
def test_r4_a_tombstone_never_keys_on_truthiness(code, extra):
    """The verify's H1: refused='' beside a PASS-shaped family passed. A refused key of any
    value, or a refused: code, is a tombstone."""
    facts = _facts(_PASS_FAMILY)
    facts["row"] = {"reason_code": code,
                    "reason_detail": {"as_of": AS_OF, "k": 12, "family": _PASS_FAMILY} | extra}  # fmt: skip
    out = P.classify(facts)
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL" and "refused" in out[m]["detail"], out[m]


def test_r4_a_real_run_is_not_a_tombstone():
    """Control: the writer's normal codes never read as a refusal."""
    for code in ("no_promotion", "promoted:weather_blend_x"):
        facts = _facts(_PASS_FAMILY)
        facts["row"]["reason_code"] = code
        assert P.classify(facts)["m1"]["status"] == "PASS", code


def _plus(ts: str, **delta: Any) -> str:
    from datetime import datetime, timedelta

    return (datetime.fromisoformat(ts) + timedelta(**delta)).isoformat()


@pytest.mark.parametrize(
    ("now", "status"),
    [(_plus(AS_OF, days=8), "PASS"), (_plus(AS_OF, days=8, microseconds=1), "FAIL")],
    ids=["exactly-8d", "8d-plus-1us"],
)
def test_r4_the_age_limit_is_strict_at_the_instant(now, status):
    out = P.classify(_facts(_PASS_FAMILY, now=now))
    assert out["m1"]["status"] == status, out["m1"]
    if status == "FAIL":
        assert out["m1"]["detail"].startswith("weekly runs stopped (newest record ")


@pytest.mark.parametrize(
    ("now", "status"),
    [(_plus(AS_OF, hours=-1), "PASS"), (_plus(AS_OF, hours=-1, microseconds=-1), "FAIL")],
    ids=["exactly-1h-ahead", "1h-plus-1us-ahead"],
)
def test_r4_the_future_slack_is_strict_at_the_instant(now, status):
    out = P.classify(_facts(_PASS_FAMILY, now=now))
    assert out["m1"]["status"] == status, out["m1"]
    if status == "FAIL":
        assert "is in the future" in out["m1"]["detail"]


# ── PR-A round 5 (tau's rulings on the round-4 delta panel, 2026-09-29) ──────────────


def _tr(monkeypatch: Any) -> Any:
    """The round script, whose functions write every weekly run's as_of. Registered in
    sys.modules (its dataclasses resolve their module there) for this test only."""
    import sys

    spec = importlib.util.spec_from_file_location(
        "tournament_round_r5", _REPO / "scripts" / "tournament_round.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "tournament_round_r5", mod)
    spec.loader.exec_module(mod)
    return mod


_PREV = "2026-10-05T06:42:03+00:00"


@pytest.mark.parametrize(
    "as_of",
    ["2026-10-12T07:42:05+00:60", "2026-10-12T06:42:05Z", "2026-10-12T06:42:05",
     "2026-10-12 06:42:05+00:00", "2026-10-12T02:42:05-04:00", 20261012, 20200101,
     "2026-10-12T06:42:05.000000+00:00"],
    ids=["offset-60-min", "zulu", "naive", "space", "offset-form", "json-number",
         "json-number-older", "zero-micros"],
)  # fmt: skip
def test_r5_a_non_canonical_newest_as_of_is_a_named_fail(monkeypatch, as_of):
    """Ruling 1: a row's as_of is valid only as the writer's own output, a str whose UTC
    isoformat() is itself. Anything else is malformed: here the newest write, named."""
    newest = {"as_of": as_of, "k": 12, "family": [_member("a", judged=_judged(round_at=AS_OF))]}
    rows = [_db_row(11, newest), _db_row(10, _good_detail(_PREV))]
    _stub_reads(monkeypatch, rows)
    out = P.classify(P.gather())
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL", out[m]
        assert "verdict 11" in out[m]["detail"] and "verdict 10" in out[m]["detail"], out[m]


@pytest.mark.parametrize(
    "stamp",
    ["timer", "as-of-offset", "as-of-naive", "micros"],
)
def test_r5_every_writer_as_of_is_canonical(monkeypatch, stamp):
    """Control: the round script's own stamps (a timer run's _now_iso, and --as-of through
    _as_of_utc) are canonical, as the chosen row."""
    tr = _tr(monkeypatch)
    as_of = {
        "timer": tr._now_iso(),
        "as-of-offset": tr._as_of_utc("2026-10-12T02:42:05-04:00"),
        "as-of-naive": tr._as_of_utc("2026-10-12T06:42:05"),
        "micros": tr._as_of_utc("2026-10-12T06:42:05.123456+00:00"),
    }[stamp]
    assert P._canonical_utc(as_of) is not None, as_of
    # the previous run predates every stamp here, the timer's real clock included
    prev = _good_detail("2020-01-06T06:42:03+00:00")
    picked = P.pick_run([_db_row(11, _good_detail(as_of)), _db_row(10, prev)])
    assert picked["corrupt_row"] is None and picked["row"]["verdict_id"] == 11


_NON_OBJECTS = [
    ("string", "broken"),
    ("array", [1, 2]),
    ("number", 7),
    ("null", None),
    (None, None),
    ("object", "{not json"),
    ("object", [1, 2]),
]
_NON_OBJECT_IDS = ["jsonb-string", "jsonb-array", "jsonb-number", "jsonb-null", "sql-null",
                   "typed-object-undecodable-text", "typed-object-not-a-dict"]  # fmt: skip


@pytest.mark.parametrize(("typeof", "detail"), _NON_OBJECTS, ids=_NON_OBJECT_IDS)
def test_r5_a_non_object_newest_reason_detail_is_a_named_fail_never_a_skip(
    monkeypatch, typeof, detail
):
    """Ruling 2: judged per row. A reason_detail the database does not type as an object,
    or one it types so but that is not read as one, is a malformed row under the same
    newer/older rule, never a whole-read SKIP."""
    rows = [_db_row(11, detail, typeof=typeof), _db_row(10, _good_detail(_PREV))]
    _stub_reads(monkeypatch, rows)
    out = P.classify(P.gather())
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL", out[m]
        assert "verdict 11" in out[m]["detail"] and "not a JSON object" in out[m]["detail"]


@pytest.mark.parametrize(("typeof", "detail"), _NON_OBJECTS, ids=_NON_OBJECT_IDS)
def test_r5_an_older_non_object_row_never_poisons_a_later_read(monkeypatch, typeof, detail):
    rows = [_db_row(11, _good_detail()), _db_row(9, detail, typeof=typeof)]
    _stub_reads(monkeypatch, rows)
    assert P.classify(P.gather())["m1"]["status"] == "PASS"


@pytest.mark.parametrize(
    ("as_of", "now", "status", "text"),
    [
        ("2026-10-12T06:42:05+00:00", "9999-12-31T23:59:59+00:00", "FAIL", "weekly runs stopped"),
        ("9999-12-31T23:30:00+00:00", "9999-12-31T23:59:59+00:00", "PASS", "judged"),
        ("2026-10-12T06:42:05+00:00", "0001-01-01T00:00:00+00:00", "FAIL", "is in the future"),
        ("0001-01-01T00:30:00+00:00", "0001-01-01T01:00:00+00:00", "PASS", "judged"),
    ],
    ids=["clock-at-9999", "both-at-9999", "clock-at-year-1", "both-at-year-1"],
)  # fmt: skip
def test_r5_clock_arithmetic_never_overflows(as_of, now, status, text):
    """Ruling 3: the age and future checks compare differences, so a clock or record at
    either end of the calendar is judged, never raised."""
    facts = _facts([_member("a", judged=_judged(round_at=as_of))], as_of=as_of,
                   newest_weekly_run=None, now=now)  # fmt: skip
    out = P.classify(facts)
    assert out["m1"]["status"] == status and text in out["m1"]["detail"], out["m1"]


@pytest.mark.parametrize(
    "mangle",
    [
        lambda d: d["family"][1].update(status=["experimental"]),
        lambda d: d["family"][1].update(status=None),
        lambda d: d["family"][1].update(deactivated_at=["2026-10-01T00:00:00+00:00"]),
        lambda d: d["family"][1].update(deactivated_at=5),
    ],
    ids=["list-status", "null-status", "list-deactivated_at", "int-deactivated_at"],
)
def test_r5_member_status_and_retirement_shapes_are_named_corrupt_fails(mangle):
    """Ruling 4, beside a valid member: status is a str; deactivated_at is None or a str."""
    facts = _facts([_member("a", judged=_judged()), _member("b", judged=_judged())])
    mangle(facts["row"]["reason_detail"])
    out = P.classify(facts)
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL" and "corrupt family_run record" in out[m]["detail"]
        assert "family[1] (b)" in out[m]["detail"], out[m]


def test_r5_the_writers_retirement_shapes_are_not_corrupt():
    """Control: a live θ (None) and a retired one (the writer's isoformat str)."""
    retired = _member("b", status="deprecated", judged=_judged(),
                      deactivated_at="2026-10-01T00:00:00+00:00")  # fmt: skip
    out = P.classify(_facts([_member("a", judged=_judged()), retired]))
    assert out["m1"]["status"] == "PASS", out["m1"]


@pytest.mark.parametrize(
    ("newest", "now", "status"),
    [(None, "2026-10-12T07:00:00+00:00", "PASS"), (None, "2026-10-20T06:42:06+00:00", "FAIL"),
     ("garbage", "2026-10-12T07:00:00+00:00", "PASS")],
    ids=["unreadable-pass", "unreadable-stopped", "unparseable-pass"],
)  # fmt: skip
def test_r5_m1_says_when_only_the_clock_decided(newest, now, status):
    """Ruling 6: with the weekly reference unreadable, M1's detail says the clock-only
    8-day check decided."""
    out = P.classify(_facts(_PASS_FAMILY, newest_weekly_run=newest, now=now))
    assert out["m1"]["status"] == status, out["m1"]
    assert "weekly reference unreadable; clock-only 8-day check" in out["m1"]["detail"]


def test_r5_a_readable_weekly_reference_says_nothing_of_the_clock():
    """Control: with a weekly round readable, no fallback note."""
    out = P.classify(_facts(_PASS_FAMILY))
    assert out["m1"]["status"] == "PASS" and "clock-only" not in out["m1"]["detail"]


def test_r5_control_a_negative_bonferroni_k_was_already_corrupt_in_round_3():
    """Ruling 7: a CONTROL, not a round-4 red. Coverage [None, -1] under bonferroni was
    already a named corrupt FAIL before round 4 (the element check predates it)."""
    member = _member("b", judged=_judged(method="bonferroni", coverage=[None, -1]))
    out = P.classify(_two(member))
    assert out["m1"]["status"] == "FAIL" and "family[1] (b)" in out["m1"]["detail"]


def test_r5_a_bonferroni_only_family_through_m2_alone():
    """Ruling 7 (Grok): the writer's bonferroni coverage [None, 12] driven through _m2
    alone is a FAIL (not max-stat), never a raise, and names the coverage it read."""
    member = _member("a", judged=_judged(method="bonferroni", coverage=[None, 12]))
    out = P._m2(AS_OF, [member], 12)
    assert out["status"] == "FAIL" and "coverage [None, 12]" in out["detail"], out
    full = P.classify(_facts([member]))
    assert full["m1"]["status"] == "PASS" and full["m2"]["status"] == "FAIL", full


@pytest.mark.parametrize("as_of", ["2026-10-12T06:42:05Z", "2026-10-12T07:42:05+00:60"])
def test_r5_the_classifier_itself_refuses_a_non_canonical_as_of(as_of):
    """The classifier's own contract, whatever row it is handed (pick_run filters first)."""
    facts = _facts([_member("a", judged=_judged(round_at=as_of))], as_of=as_of)
    out = P.classify(facts)
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL" and "canonical" in out[m]["detail"], out[m]


# ── PR-A round 6 (tau, 2026-09-29): the database's JSON type, never a second decode ──────


def test_r6_a_jsonb_string_holding_a_record_is_malformed_never_a_second_decode(monkeypatch):
    """OpenAI's repro: verdict 11 is a jsonb STRING whose text is a fresh PASS-shaped
    record. psycopg2 hands it over as a str; decoding it again forged a record, verdict 11
    was chosen and M1-M3 PASSed. The database says string, so it is malformed and, as the
    newest write, named."""
    import json

    forged = json.dumps(_good_detail())
    rows = [_db_row(11, forged), _db_row(10, _good_detail(_PREV))]
    assert rows[0][2] == "string"
    _stub_reads(monkeypatch, rows)
    out = P.classify(P.gather())
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL", out[m]
        assert "verdict 11" in out[m]["detail"] and "a JSON string" in out[m]["detail"]


def test_r6_an_older_jsonb_string_holding_a_record_is_ignored(monkeypatch):
    import json

    rows = [_db_row(11, _good_detail()), _db_row(9, json.dumps(_good_detail(_PREV)))]
    _stub_reads(monkeypatch, rows)
    facts = P.gather()
    assert facts["row"]["verdict_id"] == 11 and facts["corrupt_row"] is None
    assert P.classify(facts)["m1"]["status"] == "PASS"


def test_r6_a_text_driver_object_is_read(monkeypatch):
    """Control: a driver that returns jsonb as text, for a row the database types as an
    object, is decoded (the only str that ever is)."""
    import json

    rows = [_db_row(11, json.dumps(_good_detail()), typeof="object")]
    _stub_reads(monkeypatch, rows)
    assert P.classify(P.gather())["m1"]["status"] == "PASS"


@pytest.mark.parametrize("path", ["record", "tombstone"])
def test_r6_the_writers_stored_as_of_is_canonical_and_chosen(tmp_path, monkeypatch, path):
    """tau's item 2: the family_run writer stores only the run_as_of it is handed. Driven
    through auto_promote_eligible with the round script's own stamp (_as_of_utc of an
    offset input), the stored row is canonical, chosen over an older run, and classified:
    PASS-shaped for a run's record, the refusal for a run with no baseline round."""
    from datetime import datetime, timedelta

    import sibyl.research.verdicts as V

    from ..research.test_weather_paired_gate import _decide, _good25, _v3_tour

    stored: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: stored.append(kw) or 1)
    _, t, reg, _ = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    newest = datetime.fromisoformat(max(t.state.family_matrices))
    at = newest if path == "record" else newest + timedelta(days=7)
    offset_form = at.astimezone(datetime.now().astimezone().tzinfo).isoformat()
    t.run_as_of = _tr(monkeypatch)._as_of_utc(offset_form)
    _decide(t, reg)
    (row,) = [r for r in stored if r["subject_kind"] == "family_run"]
    assert row["reason_detail"]["as_of"] == t.run_as_of
    assert P._canonical_utc(row["reason_detail"]["as_of"]) is not None
    older = _good_detail("2020-01-06T06:42:03+00:00")
    picked = P.pick_run([
        (11, row["reason_code"], "object", row["reason_detail"], row["bar"],
         "2026-10-12 06:50:00+00", "k11"),
        _db_row(10, older),
    ])  # fmt: skip
    assert picked["corrupt_row"] is None and picked["row"]["verdict_id"] == 11
    if path == "tombstone":
        out = P.classify({**picked, "registry": {}, "k_registry": 12,
                          "newest_weekly_run": None, "now": t.run_as_of})  # fmt: skip
        assert out["m1"]["status"] == "FAIL" and "refused" in out["m1"]["detail"]
