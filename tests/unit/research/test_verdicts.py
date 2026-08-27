"""tests/unit/research/test_verdicts.py — fingerprint identity + fail-soft write path."""

from __future__ import annotations

from datetime import date

import pytest

from sibyl.research.regime_label import RegimeVerdict
from sibyl.research.verdicts import (
    VALID_OUTCOMES,
    record_verdict,
    subject_fingerprint,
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


def test_fingerprint_is_order_insensitive():
    d1 = {"parent_model_id": "v7", "feature_subset": ["a", "b"], "hyperparams": {"lr": 0.1}}
    d2 = {"hyperparams": {"lr": 0.1}, "feature_subset": ["b", "a"], "parent_model_id": "v7"}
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
        f"INSERT misalignment: {n_cols} columns, {n_marks} placeholders, "
        f"{len(params)} params"
    )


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
