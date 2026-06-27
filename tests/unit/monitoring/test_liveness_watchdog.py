"""Tests for the cross-domain liveness / dormant-book watchdog (assess core)."""

from __future__ import annotations

from sibyl.monitoring.liveness_watchdog import (
    DomainActivity,
    assess_liveness,
    gather_activity,
)


class _FakeDB:
    """Returns canned rows for the two _counts queries, in call order (recent, prior).

    Mirrors the SQL: GROUP BY domain only returns domains WITH events in the window,
    so a silent domain is ABSENT (not a 0-count row).
    """

    def __init__(self, recent_rows, prior_rows):
        self._queue = [recent_rows, prior_rows]

    def fetch_all_dicts(self, query, params=None):
        return self._queue.pop(0)


def test_gather_activity_builds_recent_vs_prior_windows():
    db = _FakeDB(
        recent_rows=[{"domain": "economics", "n": 30}],  # crypto absent -> 0 recent
        prior_rows=[{"domain": "crypto", "n": 50}, {"domain": "economics", "n": 40}],
    )
    activity = gather_activity(db, recent_hours=72, prior_hours=72)
    by = {a.domain: a for a in activity}
    assert by["crypto"].recent == 0 and by["crypto"].prior == 50
    assert by["economics"].recent == 30 and by["economics"].prior == 40
    # end-to-end: crypto went silent -> dormant
    assert assess_liveness(activity).dormant_domains == ("crypto",)


def test_dormant_when_was_active_now_silent():
    v = assess_liveness([DomainActivity("crypto", recent=0, prior=50)], min_prior=5)
    assert v.is_dormant
    assert v.dormant_domains == ("crypto",)


def test_legitimately_idle_domain_not_flagged():
    # NFL offseason: zero recent AND zero prior -> not "went silent", just idle.
    v = assess_liveness([DomainActivity("nfl", recent=0, prior=0)], min_prior=5)
    assert not v.is_dormant


def test_active_domain_ok():
    v = assess_liveness([DomainActivity("crypto", recent=40, prior=50)], min_prior=5)
    assert not v.is_dormant


def test_below_min_prior_not_flagged():
    # only 3 prior events (< min_prior) -> not confidently "was active" -> no alarm.
    v = assess_liveness([DomainActivity("weather", recent=0, prior=3)], min_prior=5)
    assert not v.is_dormant


def test_recent_nonzero_never_dormant():
    v = assess_liveness([DomainActivity("economics", recent=1, prior=999)], min_prior=5)
    assert not v.is_dormant


def test_mixed_and_summary_line():
    v = assess_liveness(
        [
            DomainActivity("crypto", 0, 50),  # dormant
            DomainActivity("economics", 30, 40),  # ok
            DomainActivity("nfl", 0, 0),  # idle
        ],
        min_prior=5,
    )
    assert v.dormant_domains == ("crypto",)
    line = v.summary_line()
    assert "DORMANT" in line
    assert "crypto=0/50!" in line
    assert "nfl=0/0" in line and "nfl=0/0!" not in line  # idle, not flagged


def test_empty_input_is_ok():
    v = assess_liveness([], min_prior=5)
    assert not v.is_dormant
    assert v.dormant_domains == ()
