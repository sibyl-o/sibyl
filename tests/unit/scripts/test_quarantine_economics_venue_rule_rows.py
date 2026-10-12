"""scripts/quarantine_economics_venue_rule_rows.py: the evidence, the classifier, and the
dry-run / refuse / apply control flow, including the re-plan inside the write transaction."""

from __future__ import annotations

import importlib.util
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from sibyl.domains.economics.venue_terms import venue_outcome

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "quarantine_economics_venue_rule_rows.py"


def _mod() -> Any:
    name = "quarantine_economics_venue_rule_rows"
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


def _rows(cid: str, n: int, *, outcome=True, value=1.5001516732581655, quar=False, reason=None):
    return [(f"{cid}-{i:04d}", cid, outcome, value, quar, reason) for i in range(n)]


def _clean() -> list[tuple]:
    return _rows("KXGDP-26JUL30-T1.5", 11) + _rows("KXGDP-26Q2-T1.5", 622)


def test_the_evidence_is_the_measurement_and_the_venue_rule_flips_it():
    assert sum(n for _c, n, _o, _v in M.EVIDENCE) == 633
    for cid, _n, outcome, value in M.EVIDENCE:
        # Recorded YES; the venue rule (strict, one-decimal) says NO for a 1.5 strike.
        assert outcome is True
        assert venue_outcome("gdp", "above", 1.5, value) is False, cid


def test_a_clean_database_plans_every_row():
    p = M.plan(_clean(), M.EVIDENCE, reason=M.REASON)
    assert p["broken"] == [] and p["other_reason"] == [] and p["already"] == []
    assert [(c, len(todo)) for c, _o, _v, todo in p["quarantine"]] == [
        ("KXGDP-26JUL30-T1.5", 11),
        ("KXGDP-26Q2-T1.5", 622),
    ]


def test_a_count_that_moved_refuses_the_contract():
    rows = _rows("KXGDP-26JUL30-T1.5", 12) + _rows("KXGDP-26Q2-T1.5", 622)
    p = M.plan(rows, M.EVIDENCE, reason=M.REASON)
    assert [c for c, _w in p["broken"]] == ["KXGDP-26JUL30-T1.5"]


def test_a_verdict_or_value_that_moved_refuses_the_contract():
    flipped = _rows("KXGDP-26JUL30-T1.5", 10)
    flipped += [("p-flip", "KXGDP-26JUL30-T1.5", False, 1.5001516732581655, False, None)]
    p = M.plan(flipped + _rows("KXGDP-26Q2-T1.5", 622), M.EVIDENCE, reason=M.REASON)
    assert [c for c, _w in p["broken"]] == ["KXGDP-26JUL30-T1.5"]
    revalued = _rows("KXGDP-26JUL30-T1.5", 11) + _rows("KXGDP-26Q2-T1.5", 622, value=1.5)
    p = M.plan(revalued, M.EVIDENCE, reason=M.REASON)
    assert [c for c, _w in p["broken"]] == ["KXGDP-26Q2-T1.5"]


def test_ours_is_skipped_and_any_other_state_is_left_alone():
    rows = (
        _rows("KXGDP-26JUL30-T1.5", 9)
        + [("a", "KXGDP-26JUL30-T1.5", True, 1.5001516732581655, True, M.REASON)]
        + [("b", "KXGDP-26JUL30-T1.5", True, 1.5001516732581655, True, "another reason")]
        + _rows("KXGDP-26Q2-T1.5", 622)
    )
    p = M.plan(rows, M.EVIDENCE, reason=M.REASON)
    assert p["already"] == ["a"]
    assert [pid for pid, _w in p["other_reason"]] == ["b"]
    assert len(p["quarantine"][0][3]) == 9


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
            self.rowcount = len(params[1])
            self.db.updated.append((params[3], len(params[1])))

    def fetchall(self):
        return self._rows


class _DB:
    def __init__(self, rows, locked_rows=None):
        self.rows = rows
        self.locked_rows = rows if locked_rows is None else locked_rows
        self.calls: list[str] = []
        self.updated: list[tuple[str, int]] = []

    def fetch_all(self, _sql, _params):
        return self.rows

    @contextmanager
    def transaction(self):
        class _Conn:
            def cursor(inner):  # noqa: N805
                return _Cursor(self)

        yield _Conn()


def test_the_dry_run_writes_nothing():
    db = _DB(_clean())
    assert M.run(db, apply=False) == 0
    assert db.calls == [] and db.updated == []


def test_apply_writes_each_contract_once():
    db = _DB(_clean())
    assert M.run(db, apply=True) == 0
    assert db.updated == [("KXGDP-26JUL30-T1.5", 11), ("KXGDP-26Q2-T1.5", 622)]


def test_apply_refuses_when_the_locked_plan_differs():
    db = _DB(_clean(), locked_rows=_rows("KXGDP-26JUL30-T1.5", 11) + _rows("KXGDP-26Q2-T1.5", 621))
    with pytest.raises(RuntimeError, match="plan changed"):
        M.run(db, apply=True)
    assert db.updated == []


def test_a_broken_report_refuses_before_any_write():
    db = _DB(_rows("KXGDP-26JUL30-T1.5", 11))
    assert M.run(db, apply=True) == 1
    assert db.updated == [] and "UPDATE" not in db.calls
