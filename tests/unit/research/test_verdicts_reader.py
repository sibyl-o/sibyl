"""tests/unit/research/test_verdicts_reader.py — the archive's read side.

Phases 1-2 fill `research_verdicts`; nothing read it. This is the half that
makes the loop compound rather than merely record.
"""

from __future__ import annotations

from sibyl.research.verdicts import FailureSummary, recent_failures


class _Db:
    def __init__(self, rows):
        self._rows = rows
        self.queries: list[tuple] = []

    def fetch_all_dicts(self, query, params=None):
        self.queries.append((query, params))
        return self._rows


def _row(**over):
    r = {
        "subject_fingerprint": "f" * 64,
        "subject_id": "cand_a",
        "domain": "equities",
        "outcome": "FAIL",
        "reason_code": "dsr_below_floor",
        "stage": "auto_promote",
        "regime_label": "risk_off",
        "n_seen": 2,
        "last_decided_at": "2026-08-01T00:00:00+00:00",
    }
    r.update(over)
    return r


def test_returns_summaries():
    out, stats = recent_failures(_Db([_row()]))
    assert len(out) == 1
    assert isinstance(out[0], FailureSummary)
    assert out[0].reason_code == "dsr_below_floor"
    assert stats["rows"] == 1


def test_only_failures_are_queried():
    db = _Db([])
    recent_failures(db)
    sql, _ = db.queries[0]
    assert "FAIL" in sql and "ABANDONED" in sql
    assert "'PASS'" not in sql


def test_groups_on_fingerprint_not_name():
    """Identity is the definition hash — a rename must not look like a new idea."""
    db = _Db([])
    recent_failures(db)
    sql, _ = db.queries[0]
    assert "GROUP BY" in sql
    assert "subject_fingerprint" in sql


def test_reports_how_many_rows_lack_a_regime():
    """Regime is populated only for financial domains; silently filtering is the bug."""
    _, stats = recent_failures(_Db([_row(), _row(regime_label=None)]))
    assert stats["no_regime"] == 1
    assert stats["rows"] == 2


def test_null_regime_rows_are_still_returned():
    out, _ = recent_failures(_Db([_row(regime_label=None)]))
    assert len(out) == 1
    assert out[0].regime_label is None


def test_domain_filter_is_parameterised_not_interpolated():
    db = _Db([])
    recent_failures(db, domain="crypto")
    sql, params = db.queries[0]
    assert "crypto" not in sql
    assert "crypto" in (params or ())


def test_is_fail_soft():
    class Boom:
        def fetch_all_dicts(self, *a, **k):
            raise RuntimeError("db down")

    out, stats = recent_failures(Boom())
    assert out == []
    assert stats["rows"] == 0


def test_distinct_subjects_counted():
    out, stats = recent_failures(_Db([_row(), _row(subject_fingerprint="a" * 64)]))
    assert len(out) == 2
    assert stats["distinct_subjects"] == 2
