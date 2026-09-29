"""ADR-026 v1.1.1 (weather) M4: a gate-made promotion confirmed forward, read by the probe.

M4 is met by ONE bar-v3 promotion whose trial was frozen at the flip and whose FIRST
archived look-1 record (the canary writes it once, keyed per trial) reads
``pass_superiority``, and whose look-1, recomputed now from the ledger by S2′'s stateless
function, reproduces the archived window and event set. A mismatch is DRIFT: not met, and
never a re-decision. The end-to-end case feeds the classifier a record produced by the
REAL canary writer (``retrain_loop._archive_look1``).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_REPO = Path(__file__).resolve().parents[3]


def _probe() -> Any:
    spec = importlib.util.spec_from_file_location(
        "check_v111_weather_m4", _REPO / "scripts" / "check_v111_weather.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


P = _probe()

WINDOW = ["2026-10-19T06:42:05+00:00", "2026-11-02T06:42:05+00:00"]
SHA = "a" * 64


def _look1(reason_code: str = "pass_superiority", outcome: str = "PASS",
           window: list[str] | None = None, sha: str = SHA) -> dict[str, Any]:  # fmt: skip
    return {"outcome": outcome, "reason_code": reason_code,
            "reason_detail": {"window": window or WINDOW, "event_set_sha256": sha},
            "decided_at": "2026-11-02T07:00:00+00:00"}  # fmt: skip


def _recompute(window: list[str] | None = None, sha: str = SHA, reached: bool = True):
    return {"window": window or WINDOW, "event_set_sha256": sha, "look1_reached": reached}


def _promo(name: str = "weather_blend_x", *, trial: bool = True, look1: Any = "pass",
           recompute: Any = "same") -> dict[str, Any]:  # fmt: skip
    return {
        "model_id": name,
        "promoted_at": "2026-10-19T06:45:00+00:00",
        "trial": {
            "model_version": 1,
            "registered_at": WINDOW[0],
            "min_n": 60,
            "incumbent_id": "weather_v2",
            "incumbent_version": 2,
        }
        if trial
        else None,  # fmt: skip
        "look1": _look1() if look1 == "pass" else look1,
        "recompute": _recompute() if recompute == "same" else recompute,
    }


def _m4(*promos: dict[str, Any]) -> dict[str, str]:
    return P.classify_m4({"promotions": list(promos)})


def test_the_look1_literals_are_s2s():
    from sibyl.autopilot.live_confirmation import PASS_SUPERIORITY
    from sibyl.research.weather_live_gate import WEATHER_LIVE_METRIC_KIND

    assert P.M4_METRIC == WEATHER_LIVE_METRIC_KIND == "weather_event_brier_look1"
    assert P.LOOK1_PASS == PASS_SUPERIORITY == "pass_superiority"


def test_no_promotion_yet_is_fail_pending():
    out = _m4()
    assert out["status"] == "FAIL" and "no bar-v3 paired-gate promotion" in out["detail"]


def test_a_promotion_with_no_frozen_trial_fails():
    out = _m4(_promo(trial=False, look1=None, recompute=None))
    assert out["status"] == "FAIL" and "no frozen weather_event_brier_look1 trial" in out["detail"]


def test_a_trial_with_no_look1_record_yet_is_fail_pending():
    out = _m4(_promo(look1=None, recompute=None))
    assert out["status"] == "FAIL" and "look-1 not archived yet" in out["detail"]


@pytest.mark.parametrize(
    ("code", "outcome"),
    [
        ("fail_superiority", "FAIL"),
        ("halted_in_look1_window", "INSUFFICIENT"),
        ("insufficient", "INSUFFICIENT"),
        ("pass_non_inferiority", "PASS"),
    ],  # fmt: skip
)
def test_a_first_look1_that_is_not_pass_superiority_fails(code, outcome):
    """Only look-1 counts, and only its superiority PASS confirms."""
    out = _m4(_promo(look1=_look1(code, outcome), recompute=None))
    assert out["status"] == "FAIL" and code in out["detail"], out


def test_a_record_whose_outcome_and_code_disagree_is_not_a_confirmation():
    """The canary never writes pass_superiority with a non-PASS outcome; a record that
    does is not the canary's confirmation, whatever its code says."""
    out = _m4(_promo(look1=_look1("pass_superiority", "FAIL"), recompute=None))
    assert out["status"] == "FAIL" and "pass_superiority (FAIL)" in out["detail"]


def test_a_confirmed_promotion_outranks_an_unverifiable_one():
    out = _m4(_promo("weather_blend_a", recompute={"error": "x"}), _promo("weather_blend_b"))
    assert out["status"] == "PASS" and "weather_blend_b" in out["detail"]


def test_pass_superiority_that_the_ledger_reproduces_passes():
    out = _m4(_promo())
    assert out["status"] == "PASS" and "weather_blend_x" in out["detail"]


@pytest.mark.parametrize(
    "recompute",
    [
        _recompute(sha="b" * 64),
        _recompute(window=[WINDOW[0], "2026-11-03T06:42:05+00:00"]),
        _recompute(reached=False),
    ],  # fmt: skip
    ids=["event-set", "window", "look1-no-longer-reached"],
)
def test_a_recompute_that_differs_is_drift_never_a_pass(recompute):
    out = _m4(_promo(recompute=recompute))
    assert out["status"] == "FAIL" and "DRIFT" in out["detail"], out


def test_drift_names_the_sha_move():
    out = _m4(_promo(recompute=_recompute(sha="b" * 64)))
    assert f"sha {SHA[:16]}→{'b' * 16}" in out["detail"]


def test_the_same_window_in_another_offset_is_not_drift():
    """The archived window and the recompute's both come from the trial's frozen
    registered_at, but a DB session in another time zone prints another offset: the
    instants are compared, never the strings (the N1 lesson)."""
    other = ["2026-10-19T02:42:05-04:00", "2026-11-02T01:42:05-05:00"]
    assert _m4(_promo(recompute=_recompute(window=other)))["status"] == "PASS"
    later = ["2026-10-19T02:42:05-04:00", "2026-11-02T02:42:05-05:00"]  # one hour later
    assert _m4(_promo(recompute=_recompute(window=later)))["status"] == "FAIL"


@pytest.mark.parametrize(
    "look1",
    [
        _look1() | {"reason_detail": ["not", "a", "dict"]},
        _look1() | {"reason_detail": {"window": "x", "event_set_sha256": SHA}},
    ],  # fmt: skip
    ids=["detail-list", "window-str"],
)
def test_a_corrupt_look1_record_is_a_named_fail_never_a_raise(look1):
    out = _m4(_promo(look1=look1))
    assert out["status"] == "FAIL" and "corrupt look-1 record" in out["detail"], out


def test_a_promotion_archived_twice_counts_once():
    out = _m4(_promo(look1=_look1("fail_superiority", "FAIL"), recompute=None),
              _promo(look1=_look1("fail_superiority", "FAIL"), recompute=None))  # fmt: skip
    assert out["detail"].count("weather_blend_x") == 1, out


def test_a_recompute_that_cannot_run_is_skip():
    out = _m4(_promo(recompute={"error": "FAIL-CLOSED registry unreadable"}))
    assert out["status"] == "SKIP" and "registry unreadable" in out["detail"]


def test_one_confirmed_promotion_is_enough():
    out = _m4(_promo("weather_blend_a", look1=_look1("fail_superiority", "FAIL"), recompute=None),
              _promo("weather_blend_b"))  # fmt: skip
    assert out["status"] == "PASS" and "weather_blend_b" in out["detail"]


def test_an_unverifiable_promotion_beside_failures_is_skip():
    out = _m4(_promo("weather_blend_a", look1=_look1("fail_superiority", "FAIL"), recompute=None),
              _promo("weather_blend_b", recompute={"error": "x"}))  # fmt: skip
    assert out["status"] == "SKIP"


@pytest.mark.parametrize("facts", [None, {"error": "OperationalError: no route"}])
def test_m4_facts_missing_or_unreadable_is_skip(facts):
    assert P.classify_m4(facts)["status"] == "SKIP"


def test_classify_carries_m4():
    out = P.classify({"row": None, "registry": {}, "k_registry": 12,
                      "m4": {"promotions": [_promo()]}})  # fmt: skip
    assert out["m4"]["status"] == "PASS"
    assert P.classify({"error": "x"})["m4"]["status"] == "SKIP"


_RUN = "2026-10-12T06:42:05+00:00"


def _detail(as_of: str = _RUN) -> dict[str, Any]:
    return {"as_of": as_of, "k": 12,
            "family": [{"name": "a", "digest": "d-a", "status": "experimental",
                        "n_scored_rounds": 2, "eligible_runs": 2,
                        "judged": {"round_at": as_of, "method": "maxstat", "n_events": 25,
                                   "coverage": [12, 12]}}]}  # fmt: skip


_REFUSED = {"as_of": _RUN, "refused": "no_baseline_round", "detail": "no baseline round"}


# Every return of classify() past its read-error branch, one case each. The scorecard
# keeps only a probe line that has m1, m2, m3 AND m4, so a branch that drops m4 turns
# its M1-M3 verdict into a SKIP of all four ("produced no parseable result"). classify
# attaches M4 once, outside the M1-M3 branches; these cases hold it to that.
@pytest.mark.parametrize(
    ("detail", "newest", "now", "extra", "branch"),
    [
        (None, None, None, {}, "no family_run record"),
        (None, None, None,
         {"corrupt_row": {"verdict_id": 11, "as_of": "not-a-date", "newer_than": 10}},
         "verdict 11 has as_of 'not-a-date'"),
        (_REFUSED, _RUN, _RUN, {}, "refused: no baseline round"),
        (_detail(), _RUN, _RUN, {"code": "refused:no_baseline_challenger"},
         "refused: no baseline challenger"),
        ({"as_of": "x"}, _RUN, _RUN, {}, "is not an ISO timestamp"),
        (_detail(), None, None, {}, "no readable clock"),
        (_detail(), None, "2026-10-01T00:00:00+00:00", {}, "is in the future"),
        (_detail(), None, "2026-10-30T00:00:00+00:00", {}, "weekly runs stopped"),
        (_detail(), "2026-10-19T06:42:07+00:00", "2026-10-19T07:00:00+00:00", {},
         "record missing for the newest weekly run"),
        (_detail(), _RUN, "2026-10-12T07:00:00+00:00", {}, "1 of 1 family θ judged"),
        (None, None, None,
         {"corrupt_row": {"verdict_id": 12, "as_of": None, "newer_than": 10,
                          "why": "has a reason_detail that is not a JSON object (a JSON string)"}},
         "verdict 12 has a reason_detail that is not a JSON object"),
        (_detail(), None, "2026-10-12T07:00:00+00:00", {}, "clock-only 8-day check"),
    ],
)  # fmt: skip
def test_every_classify_branch_carries_m4(detail, newest, now, extra, branch):
    m4_facts = {"promotions": [_promo()]}
    extra = dict(extra)
    code = extra.pop("code", None)
    row = None if detail is None else {"reason_detail": detail, "bar": {}, "reason_code": code}
    out = P.classify({"row": row, "registry": {"d-a": "experimental"}, "k_registry": 12,
                      "newest_weekly_run": newest, "now": now, "m4": m4_facts, **extra})  # fmt: skip
    assert branch in out["m1"]["detail"], out["m1"]  # the case reached its own branch
    assert set(out) == {"m1", "m2", "m3", "m4"}, branch
    assert out["m4"] == P.classify_m4(m4_facts), branch


# ── gather: the reads, and the recompute only where it can decide ────────────────────


class _FakeDb:
    def __init__(self, promotions, trials, look1s):
        self.promotions, self.trials, self.look1s = promotions, trials, look1s
        self.calls: list[tuple[str, tuple]] = []

    def fetch_all(self, sql: str, params: tuple = ()):
        self.calls.append((sql, params))
        if "stage = 'auto_promote'" in sql:
            return self.promotions
        if "FROM promotion_trial_registry" in sql:
            return self.trials.get(params[0], [])
        if "idempotency_key = %s" in sql:
            return self.look1s.get(params[0], [])
        raise AssertionError(f"unexpected SQL: {sql}")


def _gather(monkeypatch, db, compare):
    import sibyl.research.weather_live_gate as wlg

    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(wlg, "weather_live_comparison",
                        lambda d, **kw: (seen.append(kw), compare(**kw))[1])  # fmt: skip
    return P.gather_m4(db), seen


def test_gather_m4_reads_promotion_trial_and_first_look1_then_recomputes(monkeypatch):
    from datetime import datetime

    reg = datetime.fromisoformat(WINDOW[0])
    db = _FakeDb(
        promotions=[("weather_blend_x", "weather_blend_x", "2026-10-19T06:45:00+00:00")],
        trials={"weather_blend_x": [(1, reg, 60, "weather_v2", 2)]},
        look1s={"live_look1:weather_event_brier_look1:weather_blend_x:v1":
                [("PASS", "pass_superiority", {"window": WINDOW, "event_set_sha256": SHA},
                  "2026-11-02T07:00:00+00:00")]},
    )  # fmt: skip
    comparison = SimpleNamespace(verdict_inputs={"window": WINDOW, "event_set_sha256": SHA,
                                                 "look1_reached": True})  # fmt: skip
    facts, seen = _gather(monkeypatch, db, lambda **kw: comparison)
    (promo,) = facts["promotions"]
    assert promo["trial"]["min_n"] == 60 and promo["look1"]["reason_code"] == "pass_superiority"
    assert promo["recompute"] == _recompute()
    (kw,) = seen
    assert kw["challenger_id"] == "weather_blend_x" and kw["challenger_version"] == 1
    assert kw["registered_at"] == reg and kw["min_n"] == 60 and kw["incumbent_id"] == "weather_v2"
    assert P.classify_m4(facts)["status"] == "PASS"
    promo_sql = db.calls[0][0]
    for clause in ("outcome = 'PASS'", "written_by = 'auto:tournament'",
                   "reason_detail->'paired_gate'->>'code' = 'paired_gate_pass'",
                   "bar->>'bar_digest' = %s"):  # fmt: skip
        assert clause in promo_sql, clause
    assert db.calls[0][1] == (P.PINNED_BAR_DIGEST,)
    look1_sql = next(sql for sql, _ in db.calls if "idempotency_key = %s" in sql)
    # The FIRST record: oldest first, never newest.
    assert "written_by = 'auto:canary'" in look1_sql
    assert "ORDER BY decided_at, verdict_id" in look1_sql and "DESC" not in look1_sql


def test_gather_m4_recomputes_only_a_pass(monkeypatch):
    """A look-1 that is not a PASS decides M4 by itself; nothing is recomputed for it."""
    from datetime import datetime

    reg = datetime.fromisoformat(WINDOW[0])
    db = _FakeDb(
        promotions=[("weather_blend_x", "weather_blend_x", "2026-10-19T06:45:00+00:00")],
        trials={"weather_blend_x": [(1, reg, 60, "weather_v2", 2)]},
        look1s={"live_look1:weather_event_brier_look1:weather_blend_x:v1":
                [("FAIL", "fail_superiority", {"window": WINDOW}, "2026-11-02T07:00:00+00:00")]},
    )  # fmt: skip
    facts, seen = _gather(monkeypatch, db, lambda **kw: pytest.fail("recomputed a FAIL"))
    assert seen == [] and facts["promotions"][0]["recompute"] is None


def test_gather_m4_turns_a_recompute_refusal_or_fault_into_an_error(monkeypatch):
    from datetime import datetime

    reg = datetime.fromisoformat(WINDOW[0])
    db = _FakeDb(
        promotions=[("weather_blend_x", "weather_blend_x", "2026-10-19T06:45:00+00:00")],
        trials={"weather_blend_x": [(1, reg, 60, "weather_v2", 2)]},
        look1s={"live_look1:weather_event_brier_look1:weather_blend_x:v1":
                [("PASS", "pass_superiority", {"window": WINDOW, "event_set_sha256": SHA},
                  "2026-11-02T07:00:00+00:00")]},
    )  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: "RETIRED: 'weather_blend_x' was retired")
    assert facts["promotions"][0]["recompute"] == {
        "error": "RETIRED: 'weather_blend_x' was retired"
    }

    def boom(**kw):
        raise RuntimeError("bootstrap exploded")

    facts, _ = _gather(monkeypatch, db, boom)
    assert facts["promotions"][0]["recompute"] == {"error": "RuntimeError: bootstrap exploded"}


def test_gather_m4_a_read_fault_is_an_error_never_a_raise():
    class Boom:
        def fetch_all(self, sql, params=()):
            raise RuntimeError("no database")

    assert P.gather_m4(Boom()) == {"error": "RuntimeError: no database"}


# ── end to end: the classifier reads the REAL canary writer's record ─────────────────


def test_the_classifier_reads_a_record_the_canary_actually_wrote():
    from sibyl.autopilot import retrain_loop as rl

    written: list[dict[str, Any]] = []

    def capture(db, **kw):
        written.append(kw)
        return SimpleNamespace(status=rl._LOOK1_INSERTED)

    lc = SimpleNamespace(
        verdict="pass_superiority", passed=True, reason="look-1 bound above the margin",
        paired={"verdict_inputs": {"window": WINDOW, "event_set_sha256": SHA, "n_dates": 9,
                                   "seed": 7, "predictor_digest": "d", "spec": "v1",
                                   "spec_digest": "s", "look1_reached": True}},
        mean_delta=0.01, delta_ci_low=0.004, min_n=60, superiority_n=60, n_matched=61,
        metric_kind="weather_event_brier_look1", incumbent_id="weather_v2", incumbent_version=2,
    )  # fmt: skip
    entry = SimpleNamespace(model_id="weather_blend_x", version=1)
    status = rl._archive_look1(object(), "weather", entry, lc, "PASS", _write=capture)
    assert status == rl._LOOK1_INSERTED
    (kw,) = written
    assert kw["idempotency_key"] == P.look1_key("weather_blend_x", 1)
    look1 = {"outcome": kw["outcome"], "reason_code": kw["reason_code"],
             "reason_detail": kw["reason_detail"], "decided_at": None}  # fmt: skip
    out = _m4(_promo(look1=look1))
    assert out["status"] == "PASS", out
