"""The NYSE holiday table must be extended before it lapses.

Past ``COVERAGE_END``, ``is_trading_day`` knows weekends only, so equities snapshot rows
(dated by their decision session, ADR-028 addendum 2026-10-27) would silently treat a
holiday as a session. ``test_the_holiday_table_does_not_lapse_within_the_warning_window``
reads the REAL clock on purpose: it turns red ``COVERAGE_WARN_DAYS`` before the table
runs out, while there is still time to add the next year from nyse.com.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta

from sibyl.civil import Basis, civil_day
from sibyl.domains.equities import ingestion as ingestion_mod
from sibyl.trading.festina import nyse_calendar as cal


def test_the_holiday_table_does_not_lapse_within_the_warning_window():
    today = civil_day(datetime.now(UTC), Basis.NYSE_SESSION)
    left = cal.coverage_days_left(today)
    assert left > cal.COVERAGE_WARN_DAYS, (
        f"the NYSE holiday calendar ends {cal.COVERAGE_END} ({left} day(s) left): add the "
        "next year's holidays and half days to sibyl/trading/festina/nyse_calendar.py "
        "and move COVERAGE_END"
    )


def test_coverage_end_is_the_last_listed_year():
    """COVERAGE_END moves with the tables: the last listed holiday is in its year, and
    the table reaches into the year's last weeks (Christmas)."""
    last = max(cal._FULL_HOLIDAYS | cal._HALF_DAYS)
    assert last.year == cal.COVERAGE_END.year
    assert last >= date(cal.COVERAGE_END.year, 12, 1)


def test_coverage_days_left_counts_to_the_end_date():
    end = cal.COVERAGE_END
    assert cal.coverage_days_left(end) == 0
    assert cal.coverage_days_left(end - timedelta(days=91)) == 91
    assert cal.coverage_days_left(end + timedelta(days=1)) == -1


def _at_et_noon(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 17, 0, tzinfo=UTC)  # 12:00 EST / 13:00 EDT


def test_ingestion_warns_inside_the_window_and_not_before(caplog):
    end = cal.COVERAGE_END
    warn = cal.COVERAGE_WARN_DAYS
    with caplog.at_level(logging.WARNING, logger=ingestion_mod.__name__):
        assert (
            ingestion_mod._warn_if_calendar_lapsing(_at_et_noon(end - timedelta(warn + 1))) is False
        )
        assert not caplog.records
        assert ingestion_mod._warn_if_calendar_lapsing(_at_et_noon(end - timedelta(warn))) is True
        assert ingestion_mod._warn_if_calendar_lapsing(_at_et_noon(end + timedelta(30))) is True
    assert len(caplog.records) == 2
    assert "COVERAGE_END" in caplog.records[0].getMessage()


def test_ingest_runs_the_calendar_check(monkeypatch):
    """The check is wired into ``EquityIngestion.ingest``, not just defined."""
    import inspect

    src = inspect.getsource(ingestion_mod.EquityIngestion.ingest)
    assert "_warn_if_calendar_lapsing()" in src
