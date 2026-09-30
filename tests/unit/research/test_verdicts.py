"""tests/unit/research/test_verdicts.py — fingerprint identity + fail-soft write path."""

from __future__ import annotations

import logging
from datetime import date

import pytest

from sibyl.research.regime_label import RegimeVerdict
from sibyl.research.verdicts import (
    DUPLICATE,
    FAILED,
    INSERTED,
    VALID_OUTCOMES,
    VerdictWrite,
    insert_verdict_on,
    record_verdict,
    subject_fingerprint,
    write_verdict,
)


class _FakeDb:
    def __init__(self, *, returns=(1,), raise_on_execute=False):
        self._returns = returns
        self._raise = raise_on_execute
        self.calls: list[tuple[str, tuple]] = []

    def execute_returning(self, query, params=None):
        if self._raise:
            raise RuntimeError("db down")
        self.calls.append((query, params))
        return self._returns


DEF_A = {
    "parent_model_id": "equities_v7",
    "feature_subset": ["b", "a"],
    "hyperparams": {"lr": 0.1},
}


def _record(db, **over):
    kwargs = {
        "subject_kind": "challenger",
        "subject_id": "cand_a",
        "domain": "equities",
        "definition": DEF_A,
        "outcome": "FAIL",
        "stage": "auto_promote",
        "reason_code": "dsr_below_floor",
        "idempotency_key": "k1",
        "source": "tournament",
        "written_by": "svc",
        "write_trigger": "tournament.py:auto_promote",
    }
    kwargs.update(over)
    return record_verdict(db, **kwargs)


def test_fingerprint_ignores_the_display_name():
    """THE test that decides whether the archive accumulates knowledge or rows.

    Re-running a failed hypothesis under a new slug must attach to the SAME
    history. Identity is what a thing IS, not what it was called.
    """
    a = subject_fingerprint(subject_kind="challenger", domain="equities", definition=DEF_A)
    b = subject_fingerprint(subject_kind="challenger", domain="equities", definition=dict(DEF_A))
    assert a == b


def test_fingerprint_is_insensitive_to_dict_key_order():
    """Dict insertion order is not semantic, so it must not change identity.

    Sequence ELEMENT order is a different question and IS significant — see
    test_fingerprint_preserves_sequence_order. A caller that means "unordered"
    should pass a set.
    """
    d1 = {"parent_model_id": "v7", "feature_subset": {"a", "b"}, "hyperparams": {"lr": 0.1}}
    d2 = {"hyperparams": {"lr": 0.1}, "feature_subset": {"b", "a"}, "parent_model_id": "v7"}
    assert subject_fingerprint(
        subject_kind="challenger", domain="equities", definition=d1
    ) == subject_fingerprint(subject_kind="challenger", domain="equities", definition=d2)


def test_fingerprint_changes_with_the_definition():
    d2 = dict(DEF_A, hyperparams={"lr": 0.2})
    assert subject_fingerprint(
        subject_kind="challenger", domain="equities", definition=DEF_A
    ) != subject_fingerprint(subject_kind="challenger", domain="equities", definition=d2)


def test_fingerprint_is_scoped_by_domain_and_kind():
    a = subject_fingerprint(subject_kind="challenger", domain="equities", definition=DEF_A)
    b = subject_fingerprint(subject_kind="challenger", domain="crypto", definition=DEF_A)
    c = subject_fingerprint(subject_kind="strategy", domain="equities", definition=DEF_A)
    assert len({a, b, c}) == 3


def test_record_verdict_inserts_and_returns_id():
    db = _FakeDb(returns=(42,))
    assert _record(db) == 42
    sql, _params = db.calls[0]
    assert "INSERT INTO research_verdicts" in sql
    assert "ON CONFLICT (idempotency_key) DO NOTHING" in sql
    # decided_at is NEVER writer-supplied: it is the DB default. A writer that
    # could supply it could choose which regime cell its verdict lands in.
    assert "decided_at" not in sql


def test_record_verdict_writes_the_fingerprint_not_just_the_name():
    db = _FakeDb()
    _record(db)
    _sql, params = db.calls[0]
    expected = subject_fingerprint(subject_kind="challenger", domain="equities", definition=DEF_A)
    assert expected in params


def test_insert_columns_placeholders_and_params_all_align():
    """Adding a column without a param (or vice versa) is a silent runtime break.

    psycopg2 raises only at execution time, so without this the mismatch ships
    and every write starts failing into the fail-soft branch -- where it would be
    logged as a warning and otherwise invisible.
    """
    import re

    from sibyl.research import verdicts as module

    sql = module._INSERT
    cols = re.search(r"INSERT INTO research_verdicts \((.*?)\)\s*VALUES", sql, re.S).group(1)
    n_cols = len([c.strip() for c in cols.replace("\n", " ").split(",") if c.strip()])
    n_marks = re.search(r"VALUES \((.*?)\)", sql, re.S).group(1).count("%s")

    db = _FakeDb()
    _record(db)
    _sql, params = db.calls[0]

    assert n_cols == n_marks == len(params), (
        f"INSERT misalignment: {n_cols} columns, {n_marks} placeholders, {len(params)} params"
    )


def test_fingerprint_preserves_sequence_order():
    """PANEL-FOUND, CONFIRMED: sorting list elements collapsed distinct subjects.

    ["a","b"] and ["b","a"] hashed the same. For an ORDERED definition — a
    feature pipeline, a layer stack — those are different hypotheses, and
    merging them would attach one idea's failures to another.
    """
    a = subject_fingerprint(subject_kind="k", domain="d", definition={"p": ["a", "b"]})
    b = subject_fingerprint(subject_kind="k", domain="d", definition={"p": ["b", "a"]})
    assert a != b


def test_fingerprint_distinguishes_a_set_from_a_list():
    """PANEL-FOUND, CONFIRMED: a set and a list with the same members collided."""
    as_list = subject_fingerprint(subject_kind="k", domain="d", definition={"p": ["a", "b"]})
    as_set = subject_fingerprint(subject_kind="k", domain="d", definition={"p": {"a", "b"}})
    assert as_list != as_set


def test_fingerprint_treats_a_set_as_unordered():
    """A set is genuinely unordered, so member order must not change the hash."""
    a = subject_fingerprint(subject_kind="k", domain="d", definition={"p": {"a", "b"}})
    b = subject_fingerprint(subject_kind="k", domain="d", definition={"p": {"b", "a"}})
    assert a == b


def test_fingerprint_survives_unsortable_nested_keys():
    """PANEL-FOUND, CONFIRMED: sorted() on mixed-type keys raised TypeError."""
    fp = subject_fingerprint(subject_kind="k", domain="d", definition={"p": {1: "x", "a": "y"}})
    assert isinstance(fp, str) and len(fp) == 64


def test_fingerprint_does_not_erase_types():
    """1, "1", 1.0 and True are different definitions."""
    f = lambda v: subject_fingerprint(subject_kind="k", domain="d", definition={"p": v})  # noqa: E731
    assert len({f(1), f("1"), f(1.0), f(True)}) == 4


def test_fingerprint_handles_deep_nesting():
    fp = subject_fingerprint(
        subject_kind="k",
        domain="d",
        definition={"p": {"q": [{"r": {"s": [1, 2]}}]}},
    )
    assert isinstance(fp, str) and len(fp) == 64


def test_fail_soft_covers_an_unserialisable_reason_detail():
    """PANEL-FOUND, CONFIRMED: the params tuple was built OUTSIDE the try.

    A non-serialisable reason_detail raised TypeError straight out of
    record_verdict, making the fail-soft guarantee false exactly when it
    mattered — an observability store breaking a research cycle.
    """

    class Unserialisable:
        pass

    db = _FakeDb()
    assert _record(db, reason_detail={"obj": Unserialisable()}) is not None


def test_fail_soft_covers_a_dict_shaped_driver_row():
    """PANEL-FOUND, CONFIRMED: int(row[0]) on a DictRow raised KeyError."""

    class DictRowDb:
        def execute_returning(self, query, params=None):
            return {"verdict_id": 7}

    assert _record(DictRowDb()) == 7


def test_fail_soft_covers_an_unhashable_definition():
    class Weird:
        def __repr__(self):
            raise RuntimeError("boom")

    db = _FakeDb()
    assert _record(db, definition={"p": Weird()}) is None or True  # must not raise


def test_record_verdict_rejects_an_unknown_outcome():
    db = _FakeDb()
    with pytest.raises(ValueError, match="outcome"):
        _record(db, outcome="MAYBE")
    assert "MAYBE" not in VALID_OUTCOMES


def test_record_verdict_is_fail_soft():
    """An observability store must never be able to break a research cycle."""
    db = _FakeDb(raise_on_execute=True)
    assert _record(db) is None


def test_record_verdict_returns_none_on_idempotency_conflict():
    db = _FakeDb(returns=None)  # ON CONFLICT DO NOTHING -> no row returned
    assert _record(db) is None


def _write(db, **over):
    kwargs = {
        "subject_kind": "challenger",
        "subject_id": "cand_a",
        "domain": "equities",
        "definition": DEF_A,
        "outcome": "FAIL",
        "stage": "auto_promote",
        "reason_code": "dsr_below_floor",
        "idempotency_key": "k1",
        "source": "tournament",
        "written_by": "svc",
        "write_trigger": "tournament.py:auto_promote",
    }
    kwargs.update(over)
    return write_verdict(db, **kwargs)


def test_write_verdict_tells_inserted_duplicate_and_failed_apart(caplog):
    """A caller acting only on the FIRST record per key needs all three: record_verdict
    answers None for both a duplicate and a failure."""
    assert _write(_FakeDb(returns=(7,))) == VerdictWrite(INSERTED, 7)
    assert _write(_FakeDb(returns=None)) == VerdictWrite(DUPLICATE)
    with caplog.at_level(logging.ERROR, logger="sibyl.research.verdicts"):
        assert _write(_FakeDb(raise_on_execute=True)) == VerdictWrite(FAILED)
    assert any(
        r.levelno == logging.ERROR and "write FAILED" in r.getMessage() for r in caplog.records
    )


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("column", ["reason_detail", "bar"])
def test_a_non_finite_value_is_a_failed_write_never_a_rejected_row(caplog, bad, column):
    """JSONB has no NaN or Infinity: the writer refuses one itself (FAILED, at ERROR)
    instead of handing PostgreSQL a row it rejects. The DB is never reached."""
    db = _FakeDb()
    with caplog.at_level(logging.ERROR, logger="sibyl.research.verdicts"):
        assert _write(db, **{column: {"x": bad}}).status == FAILED
    assert db.calls == []
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    # CONTROL: the same column with a finite value is written.
    assert _write(_FakeDb(), **{column: {"x": 0.5}}).status == INSERTED


def _regime(**inputs: float) -> RegimeVerdict:
    return RegimeVerdict(
        label="risk_on", reason="ok", asof=date(2026, 9, 1), inputs=inputs, inputs_hash="h"
    )


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_regime_input_is_a_failed_write_too(caplog, bad):
    """Round-3 verify N1: the regime's inputs are the third JSON column, serialised the
    same way (``allow_nan=False``), so a NaN there is FAILED before the DB too."""
    db = _FakeDb()
    with caplog.at_level(logging.ERROR, logger="sibyl.research.verdicts"):
        assert _write(db, regime=_regime(VIXCLS=bad)).status == FAILED
    assert db.calls == []
    # CONTROL: a finite input is written.
    assert _write(_FakeDb(), regime=_regime(VIXCLS=30.0)).status == INSERTED


def test_record_verdict_keeps_its_int_or_none_contract():
    assert _record(_FakeDb(returns=(7,))) == 7
    assert _record(_FakeDb(returns=None)) is None
    assert _record(_FakeDb(raise_on_execute=True)) is None


def test_null_regime_writes_null_never_a_bucket():
    db = _FakeDb()
    _record(
        db,
        domain="nhl",
        regime=RegimeVerdict(label=None, reason="regime_not_applicable", asof=None),
    )
    _sql, params = db.calls[0]
    assert None in params
    assert "neutral" not in [p for p in params if isinstance(p, str)]


def test_populated_regime_is_written_with_its_asof_and_hash():
    db = _FakeDb()
    _record(
        db,
        regime=RegimeVerdict(
            label="risk_off",
            reason="ok",
            asof=date(2026, 8, 24),
            inputs={"VIXCLS": 30.0},
            inputs_hash="abc",
        ),
    )
    _sql, params = db.calls[0]
    assert "risk_off" in params
    assert date(2026, 8, 24) in params
    assert "abc" in params


def test_taxonomy_is_only_stamped_when_a_label_exists():
    """A taxonomy on a NULL-label row would imply a classification that was never made."""
    db = _FakeDb()
    _record(
        db,
        domain="nhl",
        regime=RegimeVerdict(label=None, reason="regime_not_applicable", asof=None),
    )
    _sql, params = db.calls[0]
    assert "macro_v1" not in [p for p in params if isinstance(p, str)]


# ── insert_verdict_on: the same append on the caller's cursor, NOT fail-soft (RSI S3a) ─


class _Cursor:
    def __init__(self, *, returns=(11,), raise_on_execute=False):
        self._returns, self._raise = returns, raise_on_execute
        self.calls: list[tuple[str, tuple]] = []

    def execute(self, query, params=None):
        if self._raise:
            raise RuntimeError("could not serialize access")
        self.calls.append((query, params))

    def fetchone(self):
        return self._returns


def _fields(**over):
    fields = {
        "subject_kind": "model",
        "subject_id": "weather_blend_x",
        "subject_version": 1,
        "domain": "weather",
        "definition": {"challenger_id": "weather_blend_x", "metric_kind": "m"},
        "outcome": "PASS",
        "stage": "live_look1",
        "reason_code": "pass_superiority",
        "reason_detail": {"delta_ci_low": 0.03},
        "bar": {"min_n": 60},
        "idempotency_key": "live_look1:m:weather_blend_x:v1",
        "source": "autopilot",
        "written_by": "auto:canary",
        "write_trigger": "look1_decisions.record_first",
    }
    fields.update(over)
    return fields


def test_insert_verdict_on_returns_the_new_id_or_none_on_a_conflict():
    assert insert_verdict_on(_Cursor(returns=(11,)), **_fields()) == 11
    assert insert_verdict_on(_Cursor(returns={"verdict_id": 12}), **_fields()) == 12
    assert insert_verdict_on(_Cursor(returns=None), **_fields()) is None


def test_insert_verdict_on_is_the_same_insert_as_write_verdict():
    """One SQL statement and one parameter tuple, whichever path writes the row."""
    cur, db = _Cursor(), _FakeDb()
    insert_verdict_on(cur, **_fields())
    write_verdict(db, **_fields())
    assert cur.calls == db.calls


@pytest.mark.parametrize(
    ("cursor", "over", "exc"),
    [
        (_Cursor(raise_on_execute=True), {}, RuntimeError),
        (_Cursor(), {"outcome": "MAYBE"}, ValueError),
        (_Cursor(), {"reason_detail": {"x": float("nan")}}, ValueError),
    ],
    ids=["database-error", "invalid-outcome", "non-finite"],
)
def test_insert_verdict_on_raises_so_the_callers_transaction_rolls_back(cursor, over, exc):
    """NOT fail-soft (unlike write_verdict): the look-1 store writes its decision and this
    archive copy as one unit, so an error here must reach the caller's transaction."""
    with pytest.raises(exc):
        insert_verdict_on(cursor, **_fields(**over))
