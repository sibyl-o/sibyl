"""Provenance for the fundamentals availability axis (DEFECT 1).

The stored fundamentals panel could not answer "what did we know, when?" — the
only date column was the fiscal period-end, which is ~30-90 days BEFORE the
10-K/10-Q that produced the numbers was accepted by the SEC. Slicing a training
walk-forward on the period-end therefore admits numbers that were not public.

Fixing that by *inventing* an availability axis would be the same defect wearing
a different hat, so every stamped ``available_date`` carries an
``available_date_source``:

* ``vendor``      — a real filing timestamp, strictly AFTER the period end.
* ``assumed_lag`` — no usable vendor timestamp; conservative SEC-deadline lag.
* ``fail_closed`` — nothing parseable; far-future sentinel, never selected.

The coverage gradient is the trap: FMP returns date-only ``acceptedDate`` values
identical to the period end for pre-EDGAR history (verified 2026-08-01 —
``/stable/income-statement?symbol=AAPL&limit=40`` returns
``1986-09-30 00:00:00`` for the 1986 fiscal year). Trusting those as filing
timestamps would re-open the exact leak the column removes.
"""

from __future__ import annotations

import math
from datetime import datetime

import pandas as pd

from sibyl.domains.equities.data.pit_availability import (
    AVAILABLE_DATE_COL,
    AVAILABLE_SOURCE_COL,
    FAIL_CLOSED_SENTINEL,
    SOURCE_ASSUMED_LAG,
    SOURCE_FAIL_CLOSED,
    SOURCE_VENDOR,
    available_date_with_source,
    filter_available,
    fundamentals_pit_column,
    latest_available,
)
from sibyl.domains.equities.ingestion import EquityIngestion


class TestAvailableDateWithSource:
    def test_real_filing_timestamp_is_marked_vendor(self):
        # Accepted Fri 2025-02-14 → next session skips the weekend AND
        # Presidents' Day (Mon 17th) → Tue 2025-02-18.
        avail, source = available_date_with_source("2024-12-31", "2025-02-14 16:30:00")
        assert (avail, source) == ("2025-02-18", SOURCE_VENDOR)

    def test_accepted_equal_to_period_end_is_assumed_not_vendor(self):
        """The coverage gradient: FMP's pre-EDGAR rows carry a date-only
        ``acceptedDate`` identical to the period end. That is a synthesized
        value, not a filing timestamp — trusting it would date a 10-K to the day
        the fiscal year closed."""
        avail, source = available_date_with_source(
            "1986-09-30", "1986-09-30 00:00:00", period_type="annual"
        )
        assert source == SOURCE_ASSUMED_LAG
        # +90d conservative annual lag, NOT next-session-after-period-end.
        assert avail == "1986-12-30"
        assert avail != "1986-10-01"  # what trusting the synthesized date gives

    def test_accepted_before_period_end_is_assumed(self):
        # A filing cannot be accepted before the period it reports has closed.
        _, source = available_date_with_source("2024-12-31", "2024-06-30")
        assert source == SOURCE_ASSUMED_LAG

    def test_missing_accepted_falls_back_to_conservative_lag(self):
        avail, source = available_date_with_source("2024-12-31", None, period_type="annual")
        assert (avail, source) == ("2025-04-01", SOURCE_ASSUMED_LAG)

    def test_quarterly_lag_is_shorter_than_annual(self):
        q, q_src = available_date_with_source("2024-09-30", None, period_type="quarter")
        a, a_src = available_date_with_source("2024-09-30", None, period_type="annual")
        assert q_src == a_src == SOURCE_ASSUMED_LAG
        assert q == "2024-11-15"  # 10-Q deadline: 45 days
        assert q < a  # the annual (10-K, 90 day) deadline is later

    def test_unparseable_everything_fails_closed(self):
        avail, source = available_date_with_source("not-a-date", "garbage")
        assert (avail, source) == (FAIL_CLOSED_SENTINEL, SOURCE_FAIL_CLOSED)
        # Must survive datetime coercion (a 9999 sentinel raises OutOfBounds).
        assert pd.to_datetime(avail) > pd.Timestamp("2100-01-01")

    def test_vendor_date_survives_an_unparseable_period_end(self):
        avail, source = available_date_with_source("not-a-date", "2025-02-14")
        assert (avail, source) == ("2025-02-18", SOURCE_VENDOR)


class TestMergeAlwaysStampsTheAxis:
    def test_column_exists_even_without_an_income_statement(self):
        """The defect as found in production: the stored panel had no
        ``available_date`` column AT ALL, so flipping the read flag was a no-op.
        The write path must stamp the axis unconditionally."""
        ratios = [{"date": "2024-12-31", "priceToEarningsRatio": 15.0}]
        rows = EquityIngestion._merge_fundamentals(ratios, [], {}, None)
        assert rows[0][AVAILABLE_DATE_COL] == "2025-04-01"
        assert rows[0][AVAILABLE_SOURCE_COL] == SOURCE_ASSUMED_LAG

    def test_real_accepted_date_is_marked_vendor(self):
        ratios = [{"date": "2024-12-31", "priceToEarningsRatio": 15.0}]
        income_statement = [{"date": "2024-12-31", "acceptedDate": "2025-02-14 16:30:00"}]
        rows = EquityIngestion._merge_fundamentals(
            ratios, [], {}, None, income_statement=income_statement
        )
        assert rows[0][AVAILABLE_DATE_COL] == "2025-02-18"
        assert rows[0][AVAILABLE_SOURCE_COL] == SOURCE_VENDOR

    def test_synthesized_accepted_date_is_not_laundered_as_vendor(self):
        """A vendor row whose acceptedDate is merely the period end must NOT be
        stamped ``vendor`` — that is the coverage gradient, end-to-end."""
        ratios = [{"date": "1986-09-30", "priceToEarningsRatio": 9.0}]
        income_statement = [{"date": "1986-09-30", "acceptedDate": "1986-09-30 00:00:00"}]
        rows = EquityIngestion._merge_fundamentals(
            ratios, [], {}, None, income_statement=income_statement
        )
        assert rows[0][AVAILABLE_SOURCE_COL] == SOURCE_ASSUMED_LAG
        assert rows[0][AVAILABLE_DATE_COL] == "1986-12-30"

    def test_availability_is_always_after_the_period_end(self):
        ratios = [
            {"date": "2023-12-31", "priceToEarningsRatio": 12.0},
            {"date": "2024-12-31", "priceToEarningsRatio": 15.0},
        ]
        income_statement = [{"date": "2024-12-31", "acceptedDate": "2025-02-14"}]
        rows = EquityIngestion._merge_fundamentals(
            ratios, [], {}, None, income_statement=income_statement
        )
        for r in rows:
            assert r[AVAILABLE_DATE_COL] > r["date"]


class TestFinnhubPathStampsTheAxis:
    """Finnhub — not FMP — is the PRIMARY fundamentals lane (FMP is the
    no-API-key fallback). Its ``series.quarterly`` entries are keyed on the
    fiscal ``period`` and carry no filing date whatsoever, so every row is an
    honest ``assumed_lag`` at the 10-Q deadline."""

    def test_quarterly_rows_get_an_assumed_45_day_axis(self):
        data = {
            "series": {"quarterly": {"peTTM": [{"period": "2024-09-30", "v": 21.0}]}},
            "metric": {},
        }
        rows = EquityIngestion._finnhub_to_fundamentals(data)
        assert rows[0][AVAILABLE_DATE_COL] == "2024-11-15"
        assert rows[0][AVAILABLE_SOURCE_COL] == SOURCE_ASSUMED_LAG


class TestReadSliceUsesTheAxis:
    def _panel(self) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "date": "2024-12-31",
                    AVAILABLE_DATE_COL: "2025-02-18",
                    AVAILABLE_SOURCE_COL: SOURCE_VENDOR,
                    "pe": 15.0,
                }
            ]
        )

    def test_column_resolution_needs_no_env_flag(self, monkeypatch):
        """Production had ``SIBYL_PIT_FUNDAMENTALS`` unset, so a flag-gated read
        leaked forever. Presence of the axis is what makes it authoritative."""
        monkeypatch.delenv("SIBYL_PIT_FUNDAMENTALS", raising=False)
        assert fundamentals_pit_column(self._panel()) == AVAILABLE_DATE_COL

    def test_legacy_panel_without_the_column_falls_back_to_period_end(self):
        legacy = pd.DataFrame([{"date": "2024-12-31", "pe": 15.0}])
        assert fundamentals_pit_column(legacy) == "date"

    def test_not_yet_filed_row_is_withheld(self, monkeypatch):
        monkeypatch.delenv("SIBYL_PIT_FUNDAMENTALS", raising=False)
        # as_of is AFTER the period-end but BEFORE the filing was accepted.
        assert latest_available(self._panel(), datetime(2025, 1, 15)) is None

    def test_row_is_admitted_once_public(self, monkeypatch):
        monkeypatch.delenv("SIBYL_PIT_FUNDAMENTALS", raising=False)
        row = latest_available(self._panel(), datetime(2025, 3, 1))
        assert row is not None and row["pe"] == 15.0

    def test_row_admitted_on_the_availability_date_itself(self, monkeypatch):
        monkeypatch.delenv("SIBYL_PIT_FUNDAMENTALS", raising=False)
        assert latest_available(self._panel(), datetime(2025, 2, 18)) is not None

    def test_partially_backfilled_panel_never_leaks_the_unstamped_rows(self):
        """A merge-save can leave old rows without an availability date. Those
        rows are not provably public, so they are dropped — never admitted on
        their (leaky) period-end."""
        df = pd.DataFrame(
            [
                {"date": "2020-12-31", AVAILABLE_DATE_COL: None, "pe": 9.0},
                {"date": "2024-12-31", AVAILABLE_DATE_COL: "2025-02-18", "pe": 15.0},
            ]
        )
        assert filter_available(df, datetime(2021, 6, 1)).empty
        kept = filter_available(df, datetime(2025, 6, 1))
        assert list(kept["pe"]) == [15.0]

    def test_dropping_unstamped_rows_is_announced_not_silent(self, caplog):
        """Losing history is the safe direction, but a silent shortening of the
        training panel looks like a modelling regression. Say it out loud."""
        import sibyl.domains.equities.data.pit_availability as pit

        pit._partial_axis_warned = False
        df = pd.DataFrame(
            [
                {"date": "2020-12-31", AVAILABLE_DATE_COL: None, "pe": 9.0},
                {"date": "2024-12-31", AVAILABLE_DATE_COL: "2025-02-18", "pe": 15.0},
            ]
        )
        with caplog.at_level("WARNING", logger=pit.__name__):
            filter_available(df, datetime(2025, 6, 1))
        assert "1/2 fundamentals rows carry no" in caplog.text

        # …and exactly once per process: this runs inside the training loop.
        caplog.clear()
        with caplog.at_level("WARNING", logger=pit.__name__):
            filter_available(df, datetime(2025, 6, 1))
        assert caplog.text == ""

    def test_fully_stamped_panel_warns_about_nothing(self, caplog):
        import sibyl.domains.equities.data.pit_availability as pit

        pit._partial_axis_warned = False
        with caplog.at_level("WARNING", logger=pit.__name__):
            filter_available(self._panel(), datetime(2025, 6, 1))
        assert caplog.text == ""

    def test_fail_closed_sentinel_row_is_never_selected(self):
        df = pd.DataFrame(
            [{"date": "2024-12-31", AVAILABLE_DATE_COL: FAIL_CLOSED_SENTINEL, "pe": 15.0}]
        )
        assert latest_available(df, datetime(2030, 1, 1)) is None


class TestServeAndTrainSliceOnTheSameColumn:
    """Fixing look-ahead on one side only converts it into train/serve skew."""

    def test_serve_path_without_as_of_orders_by_availability(self):
        # Row B has the later period end but was filed FIRST (a restatement /
        # late filer). Ordering on the period end picks the wrong row at serve.
        df = pd.DataFrame(
            [
                {"date": "2024-06-30", AVAILABLE_DATE_COL: "2025-03-03", "pe": 11.0},
                {"date": "2024-12-31", AVAILABLE_DATE_COL: "2025-02-18", "pe": 22.0},
            ]
        )
        row = latest_available(df, as_of=datetime(2025, 6, 1))
        assert row is not None and row["pe"] == 11.0

    def test_extractor_dataframe_branch_withholds_without_the_env_flag(self, monkeypatch):
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        monkeypatch.delenv("SIBYL_PIT_FUNDAMENTALS", raising=False)
        ex = EquitiesFeatureExtractor()
        df = pd.DataFrame([{"date": "2024-12-31", AVAILABLE_DATE_COL: "2025-02-18", "pe": 15.0}])
        withheld = ex._fundamental_features(df, as_of=datetime(2025, 1, 15))
        assert math.isnan(withheld["pe_ratio"])
        admitted = ex._fundamental_features(df, as_of=datetime(2025, 3, 1))
        assert admitted["pe_ratio"] == 15.0

    def test_extractor_legacy_panel_still_reads_the_period_end(self, monkeypatch):
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        monkeypatch.delenv("SIBYL_PIT_FUNDAMENTALS", raising=False)
        ex = EquitiesFeatureExtractor()
        legacy = pd.DataFrame([{"date": "2024-12-31", "pe": 15.0}])
        got = ex._fundamental_features(legacy, as_of=datetime(2025, 1, 15))
        assert got["pe_ratio"] == 15.0
