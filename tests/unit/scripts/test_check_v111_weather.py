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


def _judged(
    method: str = "maxstat", n: int = 25, coverage: list[int] | None = None
) -> dict[str, Any]:
    return {"method": method, "n_events": n, "coverage": coverage or [12, 12]}


def _facts(members: list[dict[str, Any]], *, k: int = 12, k_registry: int | None = 12,
           registry: dict[str, str] | None = None) -> dict[str, Any]:  # fmt: skip
    return {
        "row": {"reason_detail": {"as_of": "2026-10-12T06:42:05+00:00", "k": k, "family": members}},
        "registry": registry
        if registry is not None
        else {m["digest"]: m["status"] for m in members},
        "k_registry": k_registry,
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
    assert {v["status"] for v in out.values()} == {"FAIL"}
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
                      "registry": registry, "k_registry": wp.family_trial_count(reg)})  # fmt: skip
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
                      "registry": registry, "k_registry": wp.family_trial_count(reg)})  # fmt: skip
    detail = out["m1"]["detail"]
    assert out["m1"]["status"] == "FAIL", out["m1"]
    failed, _, pending = detail.partition("; not yet judged")
    assert specs[B].name in failed and specs[C].name not in failed, detail
    assert specs[C].name in pending, "retired before any eligible run: not yet judged"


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
                      "registry": registry, "k_registry": wp.family_trial_count(reg)})  # fmt: skip
    assert out["m1"]["status"] == "FAIL" and specs[C].name in out["m1"]["detail"], out["m1"]


# ── gather ───────────────────────────────────────────────────────────────────────────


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
