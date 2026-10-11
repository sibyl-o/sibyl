"""The economics release calendar: one schedule for the settler and the universe filter."""

from __future__ import annotations

from datetime import date

import pytest

from sibyl.domains.economics.release_calendar import (
    FOMC_MEETINGS,
    expected_release_date,
    resolution_date,
)


@pytest.mark.parametrize(
    ("ctype", "year", "month", "expected"),
    [
        ("cpi", 2026, 8, date(2026, 9, 13)),
        ("cpi", 2026, 12, date(2027, 1, 13)),  # year roll
        ("payrolls", 2026, 7, date(2026, 8, 7)),  # first Friday of August 2026
        ("gdp", 2026, 6, date(2026, 7, 28)),
        ("generic", 2026, 6, None),
    ],
)
def test_the_settlers_earliest_attempt_is_unchanged(ctype, year, month, expected) -> None:
    assert expected_release_date(ctype, year, month) == expected


@pytest.mark.parametrize(
    ("ctype", "extra", "expected"),
    [
        ("cpi", {"year": 2026, "month": 8}, date(2026, 9, 30)),
        ("cpi", {"year": 2026, "month": 12}, date(2027, 1, 31)),  # year roll
        ("gdp", {"year": 2026, "month": 6}, date(2026, 7, 31)),
        ("fed_decision", {"year": 2026, "month": 9}, date(2026, 9, 16)),  # the announcement
        ("fed_combo", {"year": 2026, "month": 7}, date(2026, 7, 29)),
        ("fed_decision", {"year": 2026, "month": 2}, date(2026, 2, 28)),  # no Feb meeting
        ("rate_cuts", {"year": 2026, "month": 12}, date(2026, 12, 31)),
        ("cpi_max_yoy", {"year": 2026}, None),  # no month: unknown, kept by the caller
        ("generic", {"year": 2026, "month": 7}, None),
        (None, {"year": 2026, "month": 7}, None),
        ("cpi", {"year": 2026, "month": 13}, None),
        ("cpi", {"year": "2026", "month": 7}, None),
    ],
)
def test_resolution_date(ctype, extra, expected) -> None:
    assert resolution_date(ctype, extra) == expected


@pytest.mark.parametrize(
    ("ctype", "data_year", "data_month", "actual_release"),
    [
        # PR #2530 review: the settler's earliest-attempt dates fall BEFORE these, so
        # dropping on them would lose the pre-release trading days.
        ("payrolls", 2025, 12, date(2026, 1, 9)),  # BLS: Dec 2025 payrolls on 01-09, not 01-02
        ("gdp", 2026, 6, date(2026, 7, 30)),  # BEA: Q2 2026 advance on 07-30, not 07-28
    ],
)
def test_a_contract_is_never_dropped_before_its_actual_release(
    ctype, data_year, data_month, actual_release
) -> None:
    assert expected_release_date(ctype, data_year, data_month) < actual_release
    resolved = resolution_date(ctype, {"year": data_year, "month": data_month})
    assert resolved is not None and resolved >= actual_release


def test_the_settler_reads_the_same_schedule() -> None:
    from sibyl.cli import factory

    for ctype, y, m in [("cpi", 2026, 8), ("payrolls", 2026, 7), ("gdp", 2026, 6), ("x", 2026, 1)]:
        assert factory._expected_economics_release_date(ctype, y, m) == expected_release_date(
            ctype, y, m
        )
    factory._populate_fomc_meetings()
    assert {y: tuple(d) for y, d in factory._FOMC_MEETINGS.items()} == FOMC_MEETINGS
