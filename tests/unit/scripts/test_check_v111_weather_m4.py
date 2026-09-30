"""ADR-026 v1.1.1 (weather) M4: a gate-made promotion confirmed forward, read by the probe.

M4 is met by ONE bar-v3 promotion whose trial was frozen at the flip and whose FIRST
archived look-1 record (the canary writes it once, keyed per trial) reads
``pass_superiority``, and whose look-1, recomputed now from the ledger by S2′'s stateless
function, reproduces the archived window and event set. A mismatch is DRIFT: not met, and
never a re-decision. The end-to-end case feeds the classifier a record produced by the
REAL canary writer (since RSI S3a-2a, ``single_look_canary._record`` through
``look1_decisions.record_first``).
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta, timezone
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
#: The calendar's edges, at offsets that carry them past year 1 / 9999 in UTC.
EDGE_LOW = datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=1)))
EDGE_HIGH = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-5)))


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
        "model_version": 1,
        "trial_id": 7,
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
    assert out["status"] == "FAIL" and "promoted, but no trial frozen at the flip" in out["detail"]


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
    """The three M4 reads, routed by their SQL. Rows are in each SELECT's column order:
    promotions (subject_id, model_id, model_version text, trial_id text, decided_at);
    trials keyed by (model_id, version), each at trial id ``_tid(version)`` (the natural
    key is unique, so one id per key), answered only when asked by THAT id; look-1 rows
    (outcome, reason_code, jsonb_typeof, reason_detail, decided_at), keyed by the
    idempotency key."""

    def __init__(self, promotions, trials, look1s):
        self.promotions, self.trials, self.look1s = promotions, trials, look1s
        self.calls: list[tuple[str, tuple]] = []

    def fetch_all(self, sql: str, params: tuple = ()):
        self.calls.append((sql, params))
        if "stage = 'auto_promote'" in sql:
            return self.promotions
        if "FROM promotion_trial_registry" in sql:
            trial_id, name, version = params
            return self.trials.get((name, version), []) if trial_id == _tid(version) else []
        if "idempotency_key = %s" in sql:
            return self.look1s.get(params[0], [])
        raise AssertionError(f"unexpected SQL: {sql}")


def _gather(monkeypatch, db, compare):
    import sibyl.research.weather_live_gate as wlg

    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(wlg, "weather_live_comparison",
                        lambda d, **kw: (seen.append(kw), compare(**kw))[1])  # fmt: skip
    return P.gather_m4(db), seen


FLIP = "2026-10-19T06:45:00+00:00"
NAME = "weather_blend_x"


def _tid(version: Any) -> int:
    """The trial id the fake gives the trial at ``version``."""
    return 6 + int(version)


_AUTO: Any = object()


def _promotion(version: Any = "1", name: str = NAME, at: str = FLIP,
               trial_id: Any = _AUTO) -> tuple[Any, ...]:  # fmt: skip
    """A gate promotion as the read returns it. By default it names the trial frozen for
    its version (``_tid``), as a flip whose pre-registration succeeded does."""
    if trial_id is _AUTO:
        trial_id = str(_tid(version)) if isinstance(version, str) and version.isdigit() else "7"
    return (name, name, version, trial_id, at)


def _trial(version: int = 1, registered: str | None = None) -> tuple[Any, ...]:
    from datetime import datetime

    return (version, datetime.fromisoformat(registered or WINDOW[0]), 60, "weather_v2", 2)


def _look1_row(code: str = "pass_superiority", outcome: str = "PASS", *, typeof: str = "object",
               detail: Any = None, at: str = "2026-11-02T07:00:00+00:00") -> tuple[Any, ...]:  # fmt: skip
    body = detail if detail is not None else {"window": WINDOW, "event_set_sha256": SHA}
    return (outcome, code, typeof, body, at)


def _key(version: int, name: str = NAME) -> str:
    return P.look1_key(name, version)


_SAME = SimpleNamespace(verdict_inputs={"window": WINDOW, "event_set_sha256": SHA,
                                        "look1_reached": True})  # fmt: skip


def test_gather_m4_reads_promotion_trial_and_first_look1_then_recomputes(monkeypatch):
    from datetime import datetime

    reg = datetime.fromisoformat(WINDOW[0])
    db = _FakeDb(promotions=[_promotion()], trials={(NAME, 1): [_trial()]},
                 look1s={_key(1): [_look1_row()]})  # fmt: skip
    facts, seen = _gather(monkeypatch, db, lambda **kw: _SAME)
    (promo,) = facts["promotions"]
    assert promo["model_version"] == 1 and promo["trial"]["min_n"] == 60
    assert promo["look1"]["reason_code"] == "pass_superiority"
    assert promo["recompute"] == _recompute()
    (kw,) = seen
    assert kw["challenger_id"] == NAME and kw["challenger_version"] == 1
    assert kw["registered_at"] == reg and kw["min_n"] == 60 and kw["incumbent_id"] == "weather_v2"
    assert P.classify_m4(facts)["status"] == "PASS"
    promo_sql = db.calls[0][0]
    for clause in ("outcome = 'PASS'", "written_by = 'auto:tournament'",
                   "reason_detail->'paired_gate'->>'code' = 'paired_gate_pass'",
                   "reason_detail->>'model_version'", "bar->>'bar_digest' = %s"):  # fmt: skip
        assert clause in promo_sql, clause
    assert db.calls[0][1] == (P.PINNED_BAR_DIGEST,)
    trial_call = next((sql, prm) for sql, prm in db.calls if "promotion_trial_registry" in sql)
    assert trial_call[1] == (7, NAME, 1), "the trial is bound by its id, model and version"
    look1_sql = next(sql for sql, _ in db.calls if "idempotency_key = %s" in sql)
    # Which look-1 record is FIRST is pinned by behaviour, not by this text:
    # test_r2_the_first_of_two_look1_records_decides, and on Postgres the UNIQUE
    # idempotency_key (tau, round 2: the ORDER BY text pin is dropped).
    assert "written_by = 'auto:canary'" in look1_sql
    # Round 6 (OpenAI): the canary's row at this key is a look-1 only at its stage and domain.
    assert "stage = 'live_look1'" in look1_sql and "domain = 'weather'" in look1_sql
    assert "jsonb_typeof(reason_detail)" in look1_sql


def test_gather_m4_recomputes_only_a_pass(monkeypatch):
    """A look-1 that is not a PASS decides M4 by itself; nothing is recomputed for it."""
    db = _FakeDb(promotions=[_promotion()], trials={(NAME, 1): [_trial()]},
                 look1s={_key(1): [_look1_row("fail_superiority", "FAIL")]})  # fmt: skip
    facts, seen = _gather(monkeypatch, db, lambda **kw: pytest.fail("recomputed a FAIL"))
    assert seen == [] and facts["promotions"][0]["recompute"] is None


def test_gather_m4_turns_a_recompute_refusal_or_fault_into_an_error(monkeypatch):
    db = _FakeDb(promotions=[_promotion()], trials={(NAME, 1): [_trial()]},
                 look1s={_key(1): [_look1_row()]})  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: "FAIL-CLOSED registry unreadable: x")
    assert facts["promotions"][0]["recompute"] == {"error": "FAIL-CLOSED registry unreadable: x"}

    def boom(**kw):
        raise RuntimeError("bootstrap exploded")

    facts, _ = _gather(monkeypatch, db, boom)
    assert facts["promotions"][0]["recompute"] == {"error": "RuntimeError: bootstrap exploded"}


def test_gather_m4_a_read_fault_is_an_error_never_a_raise():
    class Boom:
        def fetch_all(self, sql, params=()):
            raise RuntimeError("no database")

    assert P.gather_m4(Boom()) == {"error": "RuntimeError: no database"}


# ── PR-B round 2 (tau's rulings, 2026-09-30): the chain is bound to THE promotion ─────


def test_r2_a_revoked_promotion_never_borrows_a_later_trials_pass(monkeypatch):
    """The reproduction on e41479c93: the gate promoted v1 (its look-1 FAILED); a later
    v2 trial, with no gate promotion, has a PASS look-1. The reader took the model's
    NEWEST trial (v2) and reported M4 PASS. The chain is (model_id, version) now."""
    db = _FakeDb(
        promotions=[_promotion("1")],
        trials={(NAME, 1): [_trial(1)], (NAME, 2): [_trial(2, "2026-11-20T06:42:05+00:00")]},
        look1s={_key(1): [_look1_row("fail_inferiority", "FAIL")],
                _key(2): [_look1_row(at="2026-12-01T07:00:00+00:00")]},
    )  # fmt: skip
    facts, seen = _gather(monkeypatch, db, lambda **kw: _SAME)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL" and "fail_inferiority" in out["detail"], out
    assert seen == [], "v2 was recomputed for v1's promotion"


def test_r2_b4_a_trial_registered_after_the_flip_is_never_this_promotions(monkeypatch):
    """The verify's B4: this promotion froze no trial (pre-registration is fail-soft); a
    trial of another version, registered 20 days later, passes look-1."""
    db = _FakeDb(
        promotions=[_promotion("1")],
        trials={(NAME, 2): [_trial(2, "2026-11-08T06:45:00+00:00")]},
        look1s={_key(2): [_look1_row()]},
    )  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: _SAME)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL", out
    assert "promoted, but no trial frozen at the flip" in out["detail"], out


def test_r2_b5_the_promotions_own_trial_decides_whatever_a_later_one_says(monkeypatch):
    """The verify's B5: v1's trial fails look-1 while a later v2 passes."""
    db = _FakeDb(
        promotions=[_promotion("1")],
        trials={(NAME, 1): [_trial(1)], (NAME, 2): [_trial(2)]},
        look1s={_key(1): [_look1_row("fail_superiority", "FAIL")], _key(2): [_look1_row()]},
    )  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: _SAME)
    assert P.classify_m4(facts)["status"] == "FAIL"


@pytest.mark.parametrize("version", [None, "", "x", "1.5", "-1"],
                         ids=["null", "empty", "text", "fraction", "negative"])  # fmt: skip
def test_r2_a_promotion_that_records_no_version_is_a_named_fail(monkeypatch, version):
    """Never borrow: with no identity there is no trial of THIS flip to read."""
    db = _FakeDb(promotions=[_promotion(version)], trials={(NAME, 1): [_trial(1)]},
                 look1s={_key(1): [_look1_row()]})  # fmt: skip
    facts, seen = _gather(monkeypatch, db, lambda **kw: _SAME)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL" and "promoted, but no trial frozen at the flip" in out["detail"]
    assert seen == []


def test_r2_a_later_genuine_promotion_is_not_suppressed(monkeypatch):
    """Dedupe is per (model_id, version): v1 revoked, then a genuine v2 promotion of the
    same model confirms. One confirmed promotion meets M4."""
    db = _FakeDb(
        promotions=[_promotion("1"), _promotion("2", at="2026-11-30T06:45:00+00:00")],
        trials={(NAME, 1): [_trial(1)], (NAME, 2): [_trial(2)]},
        look1s={_key(1): [_look1_row("fail_superiority", "FAIL")], _key(2): [_look1_row()]},
    )  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: _SAME)
    assert [p["model_version"] for p in facts["promotions"]] == [1, 2]
    assert P.classify_m4(facts)["status"] == "PASS"


def test_r2_the_same_promotion_archived_twice_is_one(monkeypatch):
    db = _FakeDb(promotions=[_promotion("1"), _promotion("1")], trials={(NAME, 1): [_trial(1)]},
                 look1s={_key(1): [_look1_row()]})  # fmt: skip
    facts, seen = _gather(monkeypatch, db, lambda **kw: _SAME)
    assert len(facts["promotions"]) == 1 and len(seen) == 1


def test_r2_a_jsonb_string_look1_is_malformed_never_a_second_decode(monkeypatch):
    """The verify's E5 (PR-A round 6's class): a jsonb STRING holding a PASS record's text.
    The driver hands over a str; decoding it again forged a record and M4 PASSed."""
    import json

    forged = json.dumps({"window": WINDOW, "event_set_sha256": SHA})
    db = _FakeDb(promotions=[_promotion()], trials={(NAME, 1): [_trial()]},
                 look1s={_key(1): [_look1_row(typeof="string", detail=forged)]})  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: _SAME)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL" and "corrupt look-1 record" in out["detail"], out


def test_r2_a_text_driver_look1_object_is_read(monkeypatch):
    """Control: a driver that returns jsonb as TEXT, for a row the database types as an
    object, is decoded (the only str that ever is)."""
    import json

    text = json.dumps({"window": WINDOW, "event_set_sha256": SHA})
    db = _FakeDb(promotions=[_promotion()], trials={(NAME, 1): [_trial()]},
                 look1s={_key(1): [_look1_row(typeof="object", detail=text)]})  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: _SAME)
    assert P.classify_m4(facts)["status"] == "PASS"


def test_r2_one_corrupt_trial_row_fails_only_its_promotion(monkeypatch):
    """GLM/Grok: int(version) raising used to turn ALL of M4 into SKIP. Decoded per row, it
    fails its own promotion, and another promotion still decides."""
    other = "weather_blend_y"
    db = _FakeDb(
        promotions=[_promotion("1"), _promotion("1", name=other)],
        trials={(NAME, 1): [("x", "not-a-time", "sixty", "weather_v2", None)],
                (other, 1): [_trial(1)]},
        look1s={_key(1): [_look1_row()], _key(1, other): [_look1_row()]},
    )  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: _SAME)
    assert "error" not in facts
    bad = next(p for p in facts["promotions"] if p["model_id"] == NAME)
    assert "malformed" in (bad.get("problem") or ""), bad
    out = P.classify_m4(facts)
    assert out["status"] == "PASS" and other in out["detail"]


def test_r2_the_first_of_two_look1_records_decides(monkeypatch):
    """Pins the FIRST row (the rows[-1] mutant survived: every fixture had one row)."""
    db = _FakeDb(promotions=[_promotion()], trials={(NAME, 1): [_trial()]},
                 look1s={_key(1): [_look1_row("fail_superiority", "FAIL"),
                                   _look1_row(at="2026-11-03T07:00:00+00:00")]})  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: _SAME)
    assert P.classify_m4(facts)["status"] == "FAIL"


def test_r2_the_recompute_asks_for_a_reproduction(monkeypatch):
    """Item 4: M4's (d) reproduces the ARCHIVED look-1 whatever the θ's status now, so the
    probe asks the live comparison for a read-only reproduction."""
    db = _FakeDb(promotions=[_promotion()], trials={(NAME, 1): [_trial()]},
                 look1s={_key(1): [_look1_row()]})  # fmt: skip
    _, seen = _gather(monkeypatch, db, lambda **kw: _SAME)
    (kw,) = seen
    assert kw.get("for_reproduction") is True


def test_r2_the_paired_gate_literal_is_the_writers():
    """Kimi: the probe's literal is pinned against the writer's, not only a string."""
    from sibyl.research import tournament as tm
    from sibyl.research import weather_paired_gate as pg

    assert P.PAIRED_GATE_PASS == pg.PAIRED_GATE_PASS == tm.ReasonCode.PAIRED_GATE_PASS.value


# ── end to end: the classifier reads the REAL canary writer's record ─────────────────


def test_the_classifier_reads_a_record_the_canary_actually_wrote(monkeypatch):
    """The LIVE writer since RSI S3a-2a: the single-look canary's record
    (``single_look_canary._record``) through ``look1_decisions.record_first``, whose
    ``research_verdicts`` copy is what the probe reads. (Before S3a-2a it was
    ``retrain_loop._archive_look1``, retired with S2''s look-1 block.)"""
    from sibyl.autopilot import look1_decisions as L
    from sibyl.autopilot import single_look_canary as slc
    from unit.autopilot.test_look1_decisions import _PgLike

    written: list[dict[str, Any]] = []
    real = L.insert_verdict_on

    def capture(cur: Any, **kw: Any) -> Any:
        written.append(kw)
        return real(cur, **kw)

    monkeypatch.setattr(L, "insert_verdict_on", capture)
    lc = SimpleNamespace(
        verdict="pass_superiority", passed=True, reason="look-1 bound above the margin",
        paired={"verdict_inputs": {"window": WINDOW, "event_set_sha256": SHA, "n_dates": 9,
                                   "seed": 7, "predictor_digest": "d", "spec": "v1",
                                   "spec_digest": "s", "look1_reached": True}},
        mean_delta=0.01, delta_ci_low=0.004, min_n=60, superiority_n=60, n_matched=61,
        metric_kind="weather_event_brier_look1", incumbent_id="weather_v2", incumbent_version=2,
    )  # fmt: skip
    entry = SimpleNamespace(model_id="weather_blend_x", version=1)
    store = _PgLike()
    slc._record(store, "weather", entry, lc, "PASS")
    assert P.look1_key("weather_blend_x", 1) in store.store  # the decision landed
    (kw,) = written
    assert kw["idempotency_key"] == P.look1_key("weather_blend_x", 1)
    # Round 3 (Kimi): the writer label and stage the probe filters on are the WRITER's.
    # Round 6: and the domain (the LIVE writer; the read now filters on stage and domain).
    assert kw["written_by"] == P.LOOK1_WRITER and kw["stage"] == P.LOOK1_STAGE == "live_look1"
    assert kw["domain"] == "weather"
    # decided_at is the database's now() (the writer never supplies it): any instant after
    # the trial's registration, as a real look-1 is.
    look1 = {"outcome": kw["outcome"], "reason_code": kw["reason_code"],
             "reason_detail": kw["reason_detail"],
             "decided_at": "2026-11-02T07:00:00+00:00"}  # fmt: skip
    out = _m4(_promo(look1=look1))
    assert out["status"] == "PASS", out


def test_r5_the_probe_reads_what_the_look1_store_archives(monkeypatch):
    """Round 5 (tau): RSI S3a-1's look-1 store (``look1_decisions.record_first``) writes
    the FIRST decision and its ``research_verdicts`` archive copy in one transaction. The
    probe's key, writer label and stage are the ones that copy carries, and the classifier
    reads the copy's reason_detail (the event set and window where M4 looks) as a PASS."""
    from sibyl.autopilot import look1_decisions as L
    from unit.autopilot.test_look1_decisions import _PgLike

    archived: list[dict[str, Any]] = []
    real = L.insert_verdict_on

    def spy(cur: Any, **kw: Any) -> Any:
        archived.append(kw)
        return real(cur, **kw)

    monkeypatch.setattr(L, "insert_verdict_on", spy)
    record = L.Look1Record(
        domain="weather", model_id="weather_blend_x", model_version=1,
        metric_kind=P.M4_METRIC, outcome="PASS", reason_code="pass_superiority",
        event_set_sha256=SHA, window_start=WINDOW[0], window_end=WINDOW[1],
        detail={"delta_ci_low": 0.004, "bar": {"min_n": 60}, "n_observations": 61},
    )  # fmt: skip
    assert L.record_first(_PgLike(), record) is True
    (kw,) = archived
    assert kw["idempotency_key"] == P.look1_key("weather_blend_x", 1) == record.key
    assert kw["written_by"] == P.LOOK1_WRITER and kw["stage"] == P.LOOK1_STAGE
    assert kw["domain"] == "weather"
    look1 = {"outcome": kw["outcome"], "reason_code": kw["reason_code"],
             "reason_detail": kw["reason_detail"],
             "decided_at": "2026-11-02T07:00:00+00:00"}  # fmt: skip
    out = _m4(_promo(look1=look1))
    assert out["status"] == "PASS", out


@pytest.mark.parametrize(
    ("value", "want"),
    [(1, 1), (3, 3), ("7", 7), (0, 0), ("0", 0), (-1, None), ("-1", None), (True, None),
     (False, None), (1.0, None), ("²", None), ("１", None), ("2147483647", 2147483647),
     ("2147483648", None), (2**31, None)],
    ids=["one", "three", "text", "zero", "text-zero", "negative", "text-negative", "bool",
         "bool-false", "float", "superscript", "fullwidth", "int4-max", "past-int4",
         "int-past-int4"],
)  # fmt: skip
def test_r5_a_version_is_a_nonnegative_integer(value, want):
    """``->>`` returns text; an int from another driver or cast is read the same way, and
    nothing that is not an INTEGER column value >= 0 is a version. Round 3 (GLM,
    OpenAI): ``"²".isdigit()`` is True and ``int("²")`` raises. Round 5 (tau): version 0
    is a real version (the weather flip binds any integer >= 0; crypto_v16b is v0), and
    rounds 2-4 refused it: 0 and -1 are pinned on both sides."""
    assert P._as_version(value) == want


@pytest.mark.parametrize(
    ("value", "want"),
    [("7", 7), (1, 1), ("1", 1), (str(2**63 - 1), 2**63 - 1), (str(2**63), None),
     ("²", None), ("", None), (None, None), (0, None), ("0", None), (-1, None)],
    ids=["text", "one", "text-one", "int8-max", "past-int8", "superscript", "empty", "none",
         "zero", "text-zero", "negative"],
)  # fmt: skip
def test_r3_a_trial_id_is_only_a_positive_bigint(value, want):
    """A BIGSERIAL starts at 1: 1 is the least trial id, 0 is none (round 5 pins both)."""
    assert P._as_trial_id(value) == want


def test_r5_a_version_0_chain_passes(monkeypatch):
    """Round 5 (tau): a θ promoted at version 0, its trial frozen at v0 and its look-1
    passed, is a genuine chain: M4 PASSes. Rounds 2-4 read "0" as no version and failed
    it as NO_TRIAL_AT_FLIP."""
    db = _FakeDb(promotions=[_promotion("0")], trials={(NAME, 0): [_trial(0)]},
                 look1s={_key(0): [_look1_row()]})  # fmt: skip
    facts, seen = _gather(monkeypatch, db, lambda **kw: _SAME)
    (promo,) = facts["promotions"]
    assert promo["model_version"] == 0 and promo["problem"] is None, promo
    (kw,) = seen
    assert kw["challenger_version"] == 0
    assert P.classify_m4(facts)["status"] == "PASS"


@pytest.mark.parametrize("field", ["registered_at", "look1_decided_at"])
@pytest.mark.parametrize(
    "edge", [EDGE_LOW, EDGE_HIGH], ids=["year-1-at-plus-1h", "year-9999-at-minus-5h"]
)
def test_r6_a_calendar_edge_instant_fails_that_promotion_never_the_read(edge, field):
    """Round 6 (OpenAI, reproduced): a datetime whose offset carries it past year 1 or
    9999 in UTC raised OverflowError in ``_instant`` and crashed the WHOLE classification,
    the genuine PASS beside it included. Now that one promotion FAILs by name, and the
    genuine one still PASSes."""
    bad = _promo("weather_blend_edge")
    if field == "registered_at":
        bad["trial"]["registered_at"] = edge
    else:
        bad["look1"]["decided_at"] = edge
    assert P._instant(edge) is None
    status, detail = P._one_m4(bad)
    assert status == "FAIL" and detail.startswith("weather_blend_edge: "), detail
    out = _m4(_promo(), bad)
    assert out["status"] == "PASS" and "weather_blend_x" in out["detail"], out


def test_r6_a_naive_datetime_is_read_as_utc():
    assert P._instant(datetime(2026, 10, 19, 6, 45)) == datetime(2026, 10, 19, 6, 45, tzinfo=UTC)


def test_r6_one_confirmed_promotion_meets_m4_beside_a_drift_sibling():
    """Round 6 (GLM): the chosen precedence, pinned. ADR-026's M4 row
    (docs/adr/026-v1.1-readiness.md, "**M4** | **A gate-made promotion confirmed
    forward**") asks for A promotion confirmed: ONE confirmed chain meets it. A sibling
    whose recompute DRIFTs is not met by itself ("not met, and never a re-decision") and
    does not unmeet the other. classify_m4 ranks PASS, then SKIP, then FAIL."""
    drift = _promo("weather_blend_drift", recompute=_recompute(sha="b" * 64))
    alone = _m4(drift)
    assert alone["status"] == "FAIL" and "DRIFT" in alone["detail"], alone
    out = _m4(drift, _promo())
    assert out["status"] == "PASS" and "weather_blend_x" in out["detail"], out
    assert "weather_blend_drift" not in out["detail"], out


def test_r5_a_negative_version_fails_that_promotion_by_name(monkeypatch):
    """A stamp of -1 is no version: that promotion FAILs by name, and nothing is read for
    it (no trial, no look-1)."""
    db = _FakeDb(promotions=[_promotion("-1", trial_id="5")], trials={}, look1s={})
    facts, seen = _gather(monkeypatch, db, lambda **kw: pytest.fail("recomputed"))
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL", out
    assert NAME in out["detail"] and "no model_version: '-1'" in out["detail"], out
    assert seen == [] and [sql for sql, _ in db.calls if "promotion_trial_registry" in sql] == []


# ── PR-B round 3 (tau, 2026-09-30): bound to the TRIAL frozen at the flip ─────────────


def test_r3_a_same_version_trial_registered_after_a_failed_freeze_is_never_borrowed(
    monkeypatch,
):
    """OpenAI's repro against b7adf0f5f: the gate promoted v1 and its fail-soft
    pre-registration FAILED, so the promotion names no trial; v1 was registered later and
    its first look-1 passes. Keyed by (model_id, version) that PASSed. Bound to the trial
    frozen AT the flip, there is none: FAIL, by name."""
    db = _FakeDb(
        promotions=[_promotion("1", trial_id=None)],
        trials={(NAME, 1): [_trial(1, "2026-11-08T06:45:00+00:00")]},
        look1s={_key(1): [_look1_row()]},
    )  # fmt: skip
    facts, seen = _gather(monkeypatch, db, lambda **kw: _SAME)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL", out
    assert P.NO_TRIAL_AT_FLIP in out["detail"] and "no frozen trial id" in out["detail"], out
    assert seen == []


def test_r3_a_stamped_id_that_is_not_this_trial_is_no_trial(monkeypatch):
    """The stamped id must be THIS model's trial at THIS version on S2′'s metric."""
    db = _FakeDb(promotions=[_promotion("1", trial_id="99")], trials={(NAME, 1): [_trial(1)]},
                 look1s={_key(1): [_look1_row()]})  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: _SAME)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL" and "trial 99" in out["detail"], out


@pytest.mark.parametrize(("version", "trial_id"), [("²", "7"), ("1", "²"), ("2147483648", "7"),
                                                    ("1", str(2**63))],
                         ids=["version-superscript", "trial-superscript", "version-past-int4",
                              "trial-past-int8"])  # fmt: skip
def test_r3_a_malformed_promotion_fails_alone_and_a_genuine_one_still_passes(
    monkeypatch, version, trial_id
):
    """One corrupt promotion used to raise inside the read and SKIP all of M4."""
    other = "weather_blend_y"
    db = _FakeDb(
        promotions=[_promotion(version, trial_id=trial_id), _promotion("1", name=other)],
        trials={(NAME, 1): [_trial(1)], (other, 1): [_trial(1)]},
        look1s={_key(1): [_look1_row()], _key(1, other): [_look1_row()]},
    )  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: _SAME)
    assert "error" not in facts, facts
    bad = next(p for p in facts["promotions"] if p["model_id"] == NAME)
    assert P.NO_TRIAL_AT_FLIP in (bad["problem"] or ""), bad
    out = P.classify_m4(facts)
    assert out["status"] == "PASS" and other in out["detail"], out


@pytest.mark.parametrize("missing", ["trial_id", "model_version"])
def test_r3_promotions_that_name_no_trial_each_fail_by_name(monkeypatch, missing):
    """DeepSeek: they were merged into one by the (model_id, version) dedupe. Each is its
    own flip that froze nothing, so each FAILs by name."""
    later = "2026-11-30T06:45:00+00:00"
    if missing == "trial_id":
        promos = [_promotion("1", trial_id=None), _promotion("2", trial_id=None, at=later)]
    else:
        promos = [_promotion(None), _promotion(None, at=later)]
    db = _FakeDb(promotions=promos, trials={}, look1s={})
    facts, _ = _gather(monkeypatch, db, lambda **kw: _SAME)
    assert len(facts["promotions"]) == 2
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL" and out["detail"].count(P.NO_TRIAL_AT_FLIP) == 2, out


# ── the S3a-1 hazard (tau, 2026-09-30): the archived look-1's hash missing or conflicting ──
# S3a-1's panel found look1_decisions copying the canary's detail but never the STORED
# event_set_sha256 (fixed on e2's side at 3070f0c26). M4 part (d) reads the archive's
# hash, so it must be robust whatever the writer: no hash is a named FAIL, never a PASS
# (even when the recompute also produced none) and never a crash; a hash that disagrees
# with the recompute is DRIFT, named.


@pytest.mark.parametrize(
    "sha", [None, "", "not-a-hash", "A" * 64, "a" * 63, 12345, "a" * 64 + "z", "a" * 65],
    ids=["none", "empty", "text", "uppercase", "short", "number", "trailing-char", "long"],
)  # fmt: skip
def test_s3a1_an_archived_look1_without_a_hash_is_a_named_fail(sha):
    look1 = _look1()
    look1["reason_detail"]["event_set_sha256"] = sha
    # The recompute "agrees", so a bare equality would PASS None == None.
    out = _m4(_promo(look1=look1, recompute=_recompute(sha=sha)))
    assert out["status"] == "FAIL", out
    assert "corrupt look-1 record" in out["detail"] and "event_set_sha256" in out["detail"], out


def test_s3a1_an_archived_look1_missing_the_hash_key_is_a_named_fail():
    look1 = _look1()
    del look1["reason_detail"]["event_set_sha256"]
    out = _m4(_promo(look1=look1))
    assert out["status"] == "FAIL" and "corrupt look-1 record" in out["detail"], out


def test_s3a1_a_conflicting_archived_hash_is_named_drift():
    """The archive names another hash than the ledger reproduces (the store's)."""
    out = _m4(_promo(look1=_look1(sha="c" * 64)))
    assert out["status"] == "FAIL" and "DRIFT" in out["detail"], out
    assert f"sha {'c' * 16}→{SHA[:16]}" in out["detail"], out


@pytest.mark.parametrize("sha", [None, "", "x", "a" * 64 + "z", "a" * 65],
                         ids=["none", "empty", "text", "trailing-char", "long"])  # fmt: skip
def test_a_recompute_without_a_hash_cannot_confirm(sha):
    """A recompute that returns no hash cannot confirm (SKIP), and is never a PASS."""
    out = _m4(_promo(recompute=_recompute(sha=sha)))
    assert out["status"] == "SKIP" and "event_set_sha256" in out["detail"], out


def test_a_recompute_that_no_longer_reaches_look1_is_drift_whatever_its_hash():
    """The ledger lost look-1's events: the recompute has no event set (no hash) AND no
    longer reaches look-1. That is DRIFT (a FAIL), never a SKIP for the missing hash."""
    out = _m4(_promo(recompute=_recompute(sha=None, reached=False)))
    assert out["status"] == "FAIL" and "DRIFT" in out["detail"], out


# ── PR-B round 4 (tau, 2026-09-30) ─────────────────────────────────────────────────────


def _one(facts, name=NAME, version=None):
    """``_one_m4`` of the promotion(s) of ``name`` (at ``version``), in read order."""
    return [P._one_m4(p) for p in facts["promotions"]
            if p["model_id"] == name and (version is None or p["model_version"] == version)]  # fmt: skip


def test_r4_a_second_flip_that_hit_the_first_flips_trial_stamps_nothing_and_fails(monkeypatch):
    """Item 1: a later flip of the same (model, version) met ON CONFLICT DO NOTHING, so it
    stamps no trial (the writer no longer re-resolves the key to the EARLIER flip's
    trial). M4 FAILs that promotion by name; the first still PASSes (control)."""
    later = "2026-11-30T06:45:00+00:00"
    db = _FakeDb(
        promotions=[_promotion("1"), _promotion("1", trial_id=None, at=later)],
        trials={(NAME, 1): [_trial(1)]}, look1s={_key(1): [_look1_row()]},
    )  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: _SAME)
    first, second = _one(facts)
    assert first[0] == "PASS", first
    assert second[0] == "FAIL" and "no frozen trial id" in second[1], second


def test_r4_a_forged_stamp_after_a_valid_chain_fails_by_name(monkeypatch):
    """Item 2: the legit v2 is archived first (its look-1 pending), then a forged v1
    stamping v2's trial. Deduped before the binding was checked, the forged one was
    swallowed as a re-run of v2. Now it is read, found unbound, and named."""
    db = _FakeDb(
        promotions=[_promotion("2"), _promotion("1", trial_id=str(_tid(2)), at="2026-11-30T06:45:00+00:00")],
        trials={(NAME, 2): [_trial(2)]}, look1s={},
    )  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: _SAME)
    out = P.classify_m4(facts)
    assert out["status"] == "FAIL", out
    (v1,) = _one(facts, version=1)
    assert v1[0] == "FAIL" and P.NO_TRIAL_AT_FLIP in v1[1] and "(v1, trial 8" in v1[1], v1
    assert "pending" in out["detail"], out  # v2 is still reported, on its own


def test_r4_a_forged_stamp_first_never_swallows_the_valid_chain_after_it(monkeypatch):
    """Item 2's other order (the verify's e3, a false FAIL): the forged v1 stamping v2's
    trial is archived FIRST, then the genuine v2. Deduped on (name, trial_id) before
    binding, the valid v2 was skipped. Now it binds, and M4 PASSes."""
    db = _FakeDb(
        promotions=[_promotion("1", trial_id=str(_tid(2))), _promotion("2", at="2026-10-20T06:45:00+00:00")],
        trials={(NAME, 2): [_trial(2)]}, look1s={_key(2): [_look1_row()]},
    )  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: _SAME)
    assert P.classify_m4(facts)["status"] == "PASS", facts


@pytest.mark.parametrize("field", ["model_version", "trial_id"])
def test_r4_an_oversized_stamp_fails_alone_and_a_genuine_one_still_passes(monkeypatch, field):
    """Item 3: "9" * 5000 passes isascii/isdigit, and int() raises (the str-digits limit)
    inside the read's outer handler, which made ALL of M4 SKIP. Bounded first, it is no
    version / no trial id, and fails that promotion by name."""
    other = "weather_blend_y"
    huge = "9" * 5000
    bad = (
        _promotion(huge, trial_id="7")
        if field == "model_version"
        else _promotion("1", trial_id=huge)
    )
    db = _FakeDb(
        promotions=[bad, _promotion("1", name=other)],
        trials={(NAME, 1): [_trial(1)], (other, 1): [_trial(1)]},
        look1s={_key(1): [_look1_row()], _key(1, other): [_look1_row()]},
    )  # fmt: skip
    facts, _ = _gather(monkeypatch, db, lambda **kw: _SAME)
    assert "error" not in facts, facts
    (b,) = _one(facts)
    assert b[0] == "FAIL" and P.NO_TRIAL_AT_FLIP in b[1], b
    assert P.classify_m4(facts)["status"] == "PASS"


# Item 10, causality: both instants are the DB's own now(), so each bound is pinned AT
# the exact instant, from both sides.
_AT = "2026-10-19T06:45:00+00:00"
_US_AFTER = "2026-10-19T06:45:00.000001+00:00"
_US_BEFORE = "2026-10-19T06:44:59.999999+00:00"


def _timed(registered: str, promoted: str, decided: str) -> dict[str, Any]:
    p = _promo()
    p["trial"] = {**p["trial"], "registered_at": registered}
    p["promoted_at"] = promoted
    p["look1"] = {**p["look1"], "decided_at": decided}
    return p


def test_r4_a_trial_registered_at_the_flips_instant_is_frozen_at_the_flip():
    assert _m4(_timed(_AT, _AT, "2026-11-02T07:00:00+00:00"))["status"] == "PASS"


def test_r4_a_trial_registered_after_the_promotion_is_not_the_flips():
    """The verify's case (g): a stamped trial registered AFTER the promotion was decided
    (only a forged INSERT gets there). One microsecond is enough."""
    out = _m4(_timed(_US_AFTER, _AT, "2026-11-02T07:00:00+00:00"))
    assert out["status"] == "FAIL" and P.NO_TRIAL_AT_FLIP in out["detail"], out


def test_r4_a_look1_decided_at_its_trials_registration_counts():
    assert _m4(_timed(_US_BEFORE, _AT, _US_BEFORE))["status"] == "PASS"


def test_r4_a_look1_decided_before_its_trial_existed_is_corrupt():
    out = _m4(_timed(_AT, _AT, _US_BEFORE))
    assert out["status"] == "FAIL" and "before its trial was registered" in out["detail"], out
