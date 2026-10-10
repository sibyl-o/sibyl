"""The economics release calendar: one schedule for the settler and the universe filter."""

from __future__ import annotations

from datetime import date

import pytest

from sibyl.domains.economics.release_calendar import expected_release_date, resolution_date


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
def test_expected_release_date(ctype, year, month, expected) -> None:
    assert expected_release_date(ctype, year, month) == expected


@pytest.mark.parametrize(
    ("ctype", "extra", "expected"),
    [
        ("cpi", {"year": 2026, "month": 7}, date(2026, 8, 13)),
        ("fed_decision", {"year": 2026, "month": 9}, date(2026, 9, 30)),
        ("fed_combo", {"year": 2026, "month": 2}, date(2026, 2, 28)),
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


def test_the_settler_reads_the_same_schedule() -> None:
    from sibyl.cli.factory import _expected_economics_release_date

    for ctype, y, m in [("cpi", 2026, 8), ("payrolls", 2026, 7), ("gdp", 2026, 6), ("x", 2026, 1)]:
        assert _expected_economics_release_date(ctype, y, m) == expected_release_date(ctype, y, m)
