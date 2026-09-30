"""#2427: a repeated infrastructure failure at a flip must page, not hide as INSUFFICIENT.

RSI S3a-1 records a failed write at the weather flip (an outage, 072 missing, a bug) as
REGISTRY_WRITE_FAILED or PREREGISTRATION_FAILED: INSUFFICIENT, retried next round. A
PERMANENT cause repeats silently. ``flip_streaks`` counts, per domain, the failed flip
ATTEMPTS since the last successful one; ``scripts/flip_write_watch.py`` pages at 2 and
recovers once when a flip in that domain succeeds.
"""

from __future__ import annotations

from typing import Any

import pytest

from sibyl.monitoring import flip_write_watch as W

T = "2026-10-{:02d}T06:42:00+00:00"


def _failed(day: int, *, domain: str = "weather", kind: str = "registry_write_failed",
            theta: str = "weather_blend_x") -> dict[str, Any]:  # fmt: skip
    return {"domain": domain, "subject_id": theta, "outcome": "INSUFFICIENT",
            "decided_at": T.format(day),
            "write_failure": {"kind": kind, "exc_type": "UndefinedTable", "pgcode": "42P01",
                              "constraint": None, "errno": None, "message": "boom"}}  # fmt: skip


def _passed(day: int, *, domain: str = "weather") -> dict[str, Any]:
    return {"domain": domain, "subject_id": "weather_blend_y", "outcome": "PASS",
            "decided_at": T.format(day), "write_failure": None}  # fmt: skip


def test_two_consecutive_failed_rounds_page() -> None:
    s = W.flip_streaks([_failed(5), _failed(12)])["weather"]
    assert s.count == 2 and s.pages
    assert [f.decided_at for f in s.failures] == [T.format(5), T.format(12)]


def test_one_failed_round_does_not_page() -> None:
    """A lone 42P01 right after a deploy is expected once (deploy order)."""
    s = W.flip_streaks([_failed(5)])["weather"]
    assert s.count == 1 and not s.pages


def test_a_successful_flip_resets_the_streak() -> None:
    s = W.flip_streaks([_failed(5), _failed(12), _passed(19)])["weather"]
    assert s.count == 0 and not s.pages and s.last_success_at == T.format(19)


def test_a_failure_after_a_success_starts_a_new_streak() -> None:
    s = W.flip_streaks([_failed(5), _failed(12), _passed(19), _failed(26)])["weather"]
    assert s.count == 1


def test_preregistration_failures_count_too() -> None:
    rows = [_failed(5, kind="registry_write_failed"), _failed(12, kind="preregistration_failed")]
    assert W.flip_streaks(rows)["weather"].count == 2


def test_rows_that_are_neither_neither_count_nor_reset() -> None:
    """TRANSITION_REFUSED (the tier is held: a correct answer), a not-selected passer, a
    FAIL: none is a flip attempt's outcome, so none counts or resets."""
    other = {"domain": "weather", "subject_id": "t", "outcome": "INSUFFICIENT",
             "decided_at": T.format(8), "write_failure": None}  # fmt: skip
    fail = {**other, "outcome": "FAIL", "decided_at": T.format(9)}
    s = W.flip_streaks([_failed(5), other, fail, _failed(12)])["weather"]
    assert s.count == 2


def test_an_unknown_failure_kind_is_not_counted() -> None:
    """Only the two infrastructure kinds: a future kind must be added on purpose."""
    s = W.flip_streaks([_failed(5), _failed(12, kind="something_else")])["weather"]
    assert s.count == 1


def test_domains_are_isolated() -> None:
    streaks = W.flip_streaks(
        [_failed(5), _failed(12, domain="crypto"), _passed(13, domain="crypto")]
    )
    assert streaks["weather"].count == 1 and streaks["crypto"].count == 0


def test_rows_are_ordered_by_decided_at_whatever_their_input_order() -> None:
    s = W.flip_streaks([_passed(19), _failed(12), _failed(5)])["weather"]
    assert s.count == 0


@pytest.mark.parametrize("n", [W.PAGE_AT - 1, W.PAGE_AT])
def test_the_page_threshold_is_exactly_page_at(n: int) -> None:
    s = W.flip_streaks([_failed(d) for d in range(1, n + 1)])["weather"]
    assert s.pages is (n >= W.PAGE_AT)


def test_the_attempts_query_selects_on_the_evidence_kind_not_the_reason_text() -> None:
    """reason_code holds the reason's DISPLAY TEXT (gmk 2026-09-30 08:27Z), so a
    reason_code filter would match nothing: the query keys on write_failure.kind."""
    sql = " ".join(W.ATTEMPTS_SQL.split())
    assert "reason_detail->'write_failure'->>'kind'" in sql
    assert "reason_code" not in sql
    assert "stage = 'auto_promote'" in sql
    for kind in W.FAILED_KINDS:
        assert f"'{kind}'" in sql


# ── #2427 round 2 ────────────────────────────────────────────────────────────────


def _keyed(row: dict[str, Any], run: str, vid: int) -> dict[str, Any]:
    """The row as archived: its verdict_id, and its key's per-round run marker."""
    return {**row, "verdict_id": vid,
            "idempotency_key": f"auto_promote|{row['domain']}|{row['subject_id']}|3|x|bar:d|run:{run}"}  # fmt: skip


def test_one_round_that_archives_both_kinds_is_one_failed_round() -> None:
    """Item 5(a): a θ whose flip failed, then another θ whose pre-registration failed, in
    ONE weekly run: two archive rows (both kept as evidence), ONE failed round."""
    run = "2026-10-05T06:30:00+00:00"
    second = {
        **_failed(5, kind="preregistration_failed", theta="b"),
        "decided_at": "2026-10-05T06:42:03+00:00",
    }  # its own now(), seconds later
    rows = [
        _keyed(_failed(5, kind="registry_write_failed", theta="a"), run, 1),
        _keyed(second, run, 2),
    ]
    s = W.flip_streaks(rows)["weather"]
    assert s.count == 1 and not s.pages
    assert len(s.failures) == 2  # the evidence of both


def test_two_runs_are_two_rounds() -> None:
    rows = [
        _keyed(_failed(5), "2026-10-05T06:30:00+00:00", 1),
        _keyed(_failed(12), "2026-10-12T06:30:00+00:00", 2),
    ]
    assert W.flip_streaks(rows)["weather"].count == 2


def test_a_tie_on_decided_at_is_broken_by_verdict_id_whatever_the_input_order() -> None:
    """Item 8: at one instant, a PASS (verdict 7) archived before a failure (verdict 8):
    the failure is the latest attempt. Stable-sort luck used to decide it."""
    fail = _keyed(_failed(12), "2026-10-12T06:30:00+00:00", 8)
    ok = {**_passed(12), "verdict_id": 7, "idempotency_key": "auto_promote|weather|y|3|p|bar:d"}
    for rows in ([ok, fail], [fail, ok]):
        s = W.flip_streaks([_failed(5), *rows])["weather"]
        assert s.count == 1 and s.last_success_at == T.format(12)


def test_the_watermark_is_the_newest_failure_s_verdict_id_even_at_one_instant() -> None:
    """Round 3: by verdict_id, not timestamp: two failures at one instant are two ids."""
    rows = [_keyed(_failed(12), "r2", 120), _keyed(_failed(12, theta="b"), "r2", 121),
            _keyed(_failed(5), "r1", 50)]  # fmt: skip
    s = W.flip_streaks(rows)["weather"]
    assert s.newest_failure_id == 121


def test_the_last_success_id_is_the_last_pass_s() -> None:
    ok = {**_passed(19), "verdict_id": 191, "idempotency_key": "auto_promote|weather|y|3|p|bar:d"}
    s = W.flip_streaks([_keyed(_failed(12), "r2", 120), ok])["weather"]
    assert (s.count, s.last_success_id) == (0, 191)


def test_the_attempts_query_reaches_back_to_an_open_incident_s_failure() -> None:
    """A window expiry never closes anything: the scan's second arm is the paged
    failure's verdict_id (pinned for real on PG)."""
    sql = " ".join(W.ATTEMPTS_SQL.split())
    assert "AND (decided_at >= now() - make_interval(days => %s) OR verdict_id >= %s)" in sql


class _MalformedDb:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        self.queries.append(" ".join(query.split()))
        return [{"domain": "weather", "n": 3}]


def test_malformed_evidence_is_counted_per_domain() -> None:
    """Item 13: rows whose write_failure is not an object, or carries no known kind (a
    string, a list, a missing or wrong-case kind), are invisible to ATTEMPTS_SQL."""
    db = _MalformedDb()
    assert W.read_malformed(db, 30) == {"weather": 3}
    (sql,) = db.queries
    assert "jsonb_typeof(reason_detail->'write_failure') IS DISTINCT FROM 'object'" in sql
    assert "reason_detail ? 'write_failure'" in sql
    assert "NOT COALESCE(reason_detail->'write_failure'->>'kind' IN (" in sql
    assert "stage = 'auto_promote'" in sql
