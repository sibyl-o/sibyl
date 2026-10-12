"""scripts/quarantine_economics_rate_cut_predictions.py: the evidence, the classifier, and
the dry-run / refuse / apply control flow, including the re-plan inside the write
transaction."""

from __future__ import annotations

import importlib.util
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from sibyl.domains.economics.parser import EconomicsContractParser
from sibyl.domains.economics.venue_terms import POINT_STRIKE_TYPES

SCRIPT = (
    Path(__file__).resolve().parents[3] / "scripts" / "quarantine_economics_rate_cut_predictions.py"
)


def _mod() -> Any:
    name = "quarantine_economics_rate_cut_predictions"
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module


M = _mod()


def _rows(cid: str, n: int, *, open_=True, quar=False, reason=None):
    return [(f"{cid}-{i:04d}", cid, open_, open_, open_, quar, reason) for i in range(n)]


def _clean() -> list[tuple]:
    return [r for cid, n, _d in M.EVIDENCE for r in _rows(cid, n)]


def _evidence(rows) -> tuple[tuple[str, int, str], ...]:
    """Evidence whose counts and id digests are the fake rows' own."""
    by: dict[str, list[str]] = {}
    for r in rows:
        by.setdefault(r[1], []).append(r[0])
    return tuple((cid, len(by[cid]), M.ids_digest(by[cid])) for cid, _n, _d in M.EVIDENCE)


EV = _evidence(_clean())


def test_the_evidence_is_the_measurement_and_every_contract_is_a_point_strike():
    assert sum(n for _c, n, _d in M.EVIDENCE) == 365
    assert all(len(d) == 64 for _c, _n, d in M.EVIDENCE)
    parser = EconomicsContractParser()
    for cid, _n, _d in M.EVIDENCE:
        meta = parser.parse(cid)
        assert meta is not None and meta.contract_type in POINT_STRIKE_TYPES, cid


def test_a_clean_database_plans_every_row():
    p = M.plan(_clean(), EV, reason=M.REASON)
    assert p["broken"] == [] and p["other_reason"] == [] and p["already"] == []
    assert [(c, len(todo)) for c, todo in p["quarantine"]] == [(c, n) for c, n, _d in EV]


def test_a_count_that_moved_refuses_the_contract():
    rows = _rows("KXRATECUTCOUNT-26DEC31-T2", 27)
    rows += [r for cid, n, _d in M.EVIDENCE[1:] for r in _rows(cid, n)]
    p = M.plan(rows, EV, reason=M.REASON)
    assert [c for c, _w in p["broken"]] == ["KXRATECUTCOUNT-26DEC31-T2"]


@pytest.mark.parametrize("closed_field", [2, 3, 4])
def test_a_row_that_is_no_longer_open_refuses_the_contract(closed_field):
    rows = _clean()
    first = list(rows[0])
    first[closed_field] = False  # settled_at, outcome or realized_value now set
    rows[0] = tuple(first)
    p = M.plan(rows, EV, reason=M.REASON)
    assert [c for c, _w in p["broken"]] == ["KXRATECUTCOUNT-26DEC31-T2"]


def test_ours_is_skipped_and_any_other_state_is_left_alone():
    cid = "KXRATECUTCOUNT-26DEC31-T2"
    rows = (
        _rows(cid, 24)
        + [("a", cid, True, True, True, True, M.REASON)]
        + [("b", cid, True, True, True, True, "another reason")]
        + [r for c, n, _d in M.EVIDENCE[1:] for r in _rows(c, n)]
    )
    p = M.plan(rows, _evidence(rows), reason=M.REASON)
    assert p["already"] == ["a"]
    assert [pid for pid, _w in p["other_reason"]] == ["b"]
    assert len(p["quarantine"][0][1]) == 24


class _Cursor:
    def __init__(self, db):
        self.db, self.rowcount, self._rows = db, 0, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params):
        self.db.calls.append(sql.split()[0])
        if "FOR UPDATE" in sql:
            self._rows = self.db.locked_rows
        elif sql.lstrip().startswith("UPDATE"):
            self.rowcount = len(params[1]) - self.db.short_by
            self.db.updated.append((params[3], len(params[1])))

    def fetchall(self):
        return self._rows


class _DB:
    def __init__(self, rows, locked_rows=None):
        self.rows = rows
        self.locked_rows = rows if locked_rows is None else locked_rows
        self.calls: list[str] = []
        self.updated: list[tuple[str, int]] = []
        self.short_by = 0

    def fetch_all(self, _sql, _params):
        return self.rows

    @contextmanager
    def transaction(self):
        class _Conn:
            def cursor(inner):  # noqa: N805
                return _Cursor(self)

        yield _Conn()


def test_an_equal_count_swap_refuses_the_contract():
    # One measured row gone, an unmeasured open row in its place: same count, other rows.
    rows = _clean()
    rows[0] = ("not-measured", rows[0][1], True, True, True, False, None)
    p = M.plan(rows, EV, reason=M.REASON)
    assert p["broken"] == [
        ("KXRATECUTCOUNT-26DEC31-T2", "the rows are not the measured rows (id digest moved)")
    ]
    assert p["quarantine"][0][0] == "KXRATECUTCOUNT-26DEC31-T3"


def test_the_real_evidence_refuses_rows_it_did_not_measure():
    # The pinned gmk digests never match fabricated ids: every contract refuses.
    p = M.plan(_clean(), M.EVIDENCE, reason=M.REASON)
    assert [c for c, _w in p["broken"]] == [c for c, _n, _d in M.EVIDENCE]


def test_the_update_re_asserts_the_open_and_unquarantined_state():
    sql = " ".join(M._QUARANTINE_SQL.split())
    for clause in (
        "settled_at IS NULL",
        "outcome IS NULL",
        "realized_value IS NULL",
        "NOT COALESCE(quarantined, FALSE)",
        "quarantine_reason IS NULL",
        "prediction_id::text = ANY(%s)",
        "contract_id = %s",
    ):
        assert clause in sql, clause


def test_the_dry_run_writes_nothing():
    db = _DB(_clean())
    assert M.run(db, apply=False, evidence=EV) == 0
    assert db.calls == [] and db.updated == []


def test_apply_writes_each_contract_once():
    db = _DB(_clean())
    assert M.run(db, apply=True, evidence=EV) == 0
    assert db.updated == [(c, n) for c, n, _d in EV]


def test_apply_refuses_when_an_update_touches_fewer_rows_than_planned():
    # The UPDATE's own predicates excluded a row the locked plan included.
    db = _DB(_clean())
    db.short_by = 1
    with pytest.raises(RuntimeError, match="touched 25 rows, planned 26"):
        M.run(db, apply=True, evidence=EV)


def test_apply_refuses_when_the_locked_plan_differs():
    locked = _clean()[1:]  # one row vanished between the report and the lock
    db = _DB(_clean(), locked_rows=locked)
    with pytest.raises(RuntimeError, match="plan changed"):
        M.run(db, apply=True, evidence=EV)
    assert db.updated == []


def test_a_broken_report_refuses_before_any_write():
    db = _DB(_rows("KXRATECUTCOUNT-26DEC31-T2", 26))
    assert M.run(db, apply=True, evidence=EV) == 1
    assert db.updated == [] and "UPDATE" not in db.calls
