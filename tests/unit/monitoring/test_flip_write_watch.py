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
