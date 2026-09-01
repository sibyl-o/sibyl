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


def test_only_failures_are_returned():
    db = _Db([])
    recent_failures(db)
    sql, _ = db.queries[0]
    assert "FAIL" in sql and "ABANDONED" in sql


def test_a_later_pass_supersedes_an_earlier_failure():
    """PANEL-FOUND (CRITICAL): filtering to failures FIRST ignored recovery.

    The inner query must consider EVERY outcome and take the latest row per
    idea; the failure filter is applied afterwards. Otherwise an idea that was
    fixed and subsequently PASSED keeps appearing under "already tried and
    failed" for the whole window — telling the model an idea is dead when the
    archive itself records that it recovered.
    """
    db = _Db([])
    recent_failures(db)
    sql, _ = db.queries[0]
    inner = sql[: sql.index(") latest")]
    # The inner ROW FILTER (the WHERE after FROM) must not mention outcome. The
    # window's COUNT(*) FILTER legitimately does, so check the clause, not the
    # whole subquery.
    inner_where = inner[inner.index("FROM research_verdicts") :]
    inner_where = inner_where[: inner_where.index("ORDER BY")]
    assert "outcome" not in inner_where, "the failure filter must NOT gate the DISTINCT ON"
    assert "WHERE outcome IN ('FAIL', 'ABANDONED')" in sql[sql.index(") latest") :]


def test_repeat_count_tallies_failures_only():
    """n_seen must mean 'failed this often', not 'has this many verdicts'."""
    db = _Db([])
    recent_failures(db)
    sql, _ = db.queries[0]
    assert "FILTER (WHERE outcome IN ('FAIL', 'ABANDONED'))" in sql


def test_collapses_on_fingerprint_not_name():
    """Identity is the definition hash — a rename must not look like a new idea."""
    db = _Db([])
    recent_failures(db)
    sql, _ = db.queries[0]
    assert "DISTINCT ON (subject_fingerprint)" in sql


def test_never_assembles_a_row_that_did_not_exist():
    """PANEL-FOUND: per-column MAX() built Frankenstein verdicts.

    `MAX(reason_code)` and `MAX(regime_label)` come from DIFFERENT rows, so an
    idea that failed `dsr_below_floor` in risk_on and `streak_below_required` in
    risk_off could be reported as `streak_below_required` in risk_on — a verdict
    that never happened, shown to the model as evidence. `MAX(outcome)` was
    separately wrong: it orders lexically, so 'FAIL' > 'ABANDONED' masked every
    abandonment behind any failure of the same idea.
    """
    db = _Db([])
    recent_failures(db)
    sql, _ = db.queries[0]
    for col in ("reason_code", "regime_label", "outcome", "subject_id", "stage"):
        assert f"MAX({col})" not in sql, f"MAX({col}) can fabricate a row that never existed"


def test_orders_by_recency_so_the_latest_verdict_wins():
    db = _Db([])
    recent_failures(db)
    sql, _ = db.queries[0]
    assert "ORDER BY subject_fingerprint, decided_at DESC" in sql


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


def test_a_newer_verdict_supersedes_an_older_failure_for_the_same_subject():
    """Why the six pre-existing `*_baseline` FAIL rows need no reader clause.

    An earlier revision of this PR added `AND subject_id NOT LIKE` to purge them
    at read time. The panel (6/7) and a check against the live archive both said
    no: that puts a SECOND, name-based definition of "baseline" in the system,
    disagreeing with `Tournament._is_baseline`'s role-first rule, and leaves a
    permanent clause every future reader must remember.

    The archive already handles it, and the mechanism is asserted here rather
    than simulated: the inner scan is unfiltered by outcome and collapses with
    DISTINCT ON to the NEWEST row per subject; only then is FAIL/ABANDONED
    applied. So the next tournament round -- which now archives a baseline as
    INSUFFICIENT, not FAIL -- supersedes the stale row by recency, with BOTH
    rows still on the record. Nothing is hidden; the later verdict wins.

    (Asserted structurally on purpose. The `_Db` fake returns its rows whatever
    the query, so a row-level test here would prove nothing about SQL Postgres
    actually runs.)
    """
    db = _Db([])
    recent_failures(db)
    sql, _ = db.queries[0]
    inner = sql.split(") latest")[0]
    outer = sql.split(") latest")[1]
    assert "DISTINCT ON (subject_fingerprint)" in inner
    assert "decided_at DESC" in inner
    # The inner scan restricts by window and domain only -- never by outcome.
    # ("FAIL" does appear in it, inside `COUNT(*) FILTER` for the n_seen tally;
    # that is a counting filter, not a row filter. The row-level property is
    # covered by test_a_later_pass_supersedes_an_earlier_failure above.)
    # Anchor on FROM: the FIRST "WHERE" in the block belongs to COUNT(*) FILTER.
    inner_where = inner.split("FROM research_verdicts", 1)[1].split("ORDER BY", 1)[0]
    assert "outcome" not in inner_where
    assert "FAIL" in outer and "ABANDONED" in outer


def test_the_reader_carries_no_name_based_baseline_rule():
    """Guard the decision above: identity belongs to `_is_baseline`, not SQL."""
    from sibyl.research.verdicts import _SELECT_FAILURES

    assert "_baseline" not in _SELECT_FAILURES
    assert "NOT LIKE" not in _SELECT_FAILURES
