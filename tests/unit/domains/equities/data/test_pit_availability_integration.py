"""Integration tests for the FMP acceptedDate PIT leak fix.

Ties the pure ``compute_available_date`` logic into the fundamentals merge and
proves the point-in-time invariant end-to-end: a filing is NOT visible before
its real availability date, even though the (leaky) period-end would expose it.
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from sibyl.domains.equities.data.accessor import DataAccessor
from sibyl.domains.equities.data.pit_availability import pit_fundamentals_enabled
from sibyl.domains.equities.ingestion import EquityIngestion


class TestMergeStampsAvailableDate:
    def test_inherits_accepted_date_from_income_statement(self):
        ratios = [{"date": "2024-12-31", "priceToEarningsRatio": 15.0}]
        income_statement = [{"date": "2024-12-31", "acceptedDate": "2025-02-14 16:30:00"}]
        rows = EquityIngestion._merge_fundamentals(
            ratios, [], {}, None, income_statement=income_statement
        )
        assert len(rows) == 1
        # Accepted Fri 2025-02-14 → next session skips the weekend + Presidents'
        # Day (Mon 17th) → Tue 2025-02-18.
        assert rows[0]["available_date"] == "2025-02-18"

    def test_fallback_when_statement_has_no_match(self):
        # Feature ON (income_statement=[]) but no matching acceptedDate → the
        # conservative annual fallback: period_end + 90d → next session.
        ratios = [{"date": "2024-12-31", "priceToEarningsRatio": 15.0}]
        rows = EquityIngestion._merge_fundamentals(ratios, [], {}, None, income_statement=[])
        assert rows[0]["available_date"] == "2025-04-01"

    def test_axis_is_stamped_even_without_an_income_statement(self):
        # The axis is stamped UNCONDITIONALLY. It used to be written only when
        # the caller supplied an income statement (i.e. only under
        # SIBYL_PIT_FUNDAMENTALS), which is why the production panel had no
        # available_date column at all and the read flag was a no-op.
        ratios = [{"date": "2024-12-31", "priceToEarningsRatio": 15.0}]
        rows = EquityIngestion._merge_fundamentals(ratios, [], {}, None)
        assert rows[0]["available_date"] == "2025-04-01"
        assert rows[0]["available_date_source"] == "assumed_lag"

    def test_join_tolerates_date_format_mismatch(self):
        # /ratios date vs /income-statement date can differ in format; the
        # normalised join must still inherit the real acceptedDate (not fall
        # back to the +90d heuristic).
        ratios = [{"date": "2024-12-31", "priceToEarningsRatio": 15.0}]
        income_statement = [{"date": "2024-12-31 00:00:00", "acceptedDate": "2025-02-14"}]
        rows = EquityIngestion._merge_fundamentals(
            ratios, [], {}, None, income_statement=income_statement
        )
        # Would be 2025-04-01 if the join missed; 2025-02-18 proves it joined.
        assert rows[0]["available_date"] == "2025-02-18"

    def test_unparseable_date_fails_closed_to_sentinel(self):
        # A garbage period-end must NOT surface as available_date (that re-opens
        # the leak) — it fails closed to a far-future, pandas-safe sentinel.
        import pandas as pd

        ratios = [{"date": "not-a-date", "priceToEarningsRatio": 15.0}]
        rows = EquityIngestion._merge_fundamentals(ratios, [], {}, None, income_statement=[])
        sentinel = rows[0]["available_date"]
        assert sentinel == "2261-12-31"
        # Must survive datetime coercion (9999 would raise OutOfBoundsDatetime).
        assert pd.to_datetime(sentinel) > pd.Timestamp("2100-01-01")

    def test_available_date_always_after_period_end(self):
        ratios = [
            {"date": "2023-12-31", "priceToEarningsRatio": 12.0},
            {"date": "2024-12-31", "priceToEarningsRatio": 15.0},
        ]
        income_statement = [{"date": "2024-12-31", "acceptedDate": "2025-02-14"}]
        rows = EquityIngestion._merge_fundamentals(
            ratios, [], {}, None, income_statement=income_statement
        )
        for r in rows:
            assert r["available_date"] > r["date"]


class TestPitInvariant:
    """The core regression: available_date blocks a look-ahead period-end leaks."""

    def test_available_date_excludes_not_yet_public_row(self):
        df = pd.DataFrame([{"date": "2024-12-31", "available_date": "2025-02-18", "pe": 15.0}])
        # as_of is AFTER the fiscal period-end but BEFORE the filing was public.
        as_of = datetime(2025, 1, 15)

        # Legacy behaviour (period-end): the row leaks in.
        leaked = DataAccessor.get_latest_before(df, as_of, "date")
        assert leaked is not None  # this is the bug the fix closes

        # Fixed behaviour (availability): the row is correctly withheld.
        honest = DataAccessor.get_latest_before(df, as_of, "available_date")
        assert honest is None

    def test_available_date_admits_row_once_public(self):
        df = pd.DataFrame([{"date": "2024-12-31", "available_date": "2025-02-18", "pe": 15.0}])
        as_of = datetime(2025, 3, 1)  # after the filing is public
        honest = DataAccessor.get_latest_before(df, as_of, "available_date")
        assert honest is not None
        assert honest["pe"] == 15.0

    def test_extractor_read_path_honours_the_axis_without_a_flag(self, monkeypatch):
        # End-to-end through the real extractor. The availability column is
        # authoritative whenever it is PRESENT — it is not flag-gated, because
        # production ran with SIBYL_PIT_FUNDAMENTALS unset and leaked for
        # exactly that reason. The flag only makes a missing axis loud.
        import math

        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        ex = EquitiesFeatureExtractor()
        df = pd.DataFrame([{"date": "2024-12-31", "available_date": "2025-02-18", "pe": 15.0}])
        as_of = datetime(2025, 1, 15)  # after period-end, before availability

        monkeypatch.delenv("SIBYL_PIT_FUNDAMENTALS", raising=False)
        assert math.isnan(ex._fundamental_features(df, as_of=as_of)["pe_ratio"])

        monkeypatch.setenv("SIBYL_PIT_FUNDAMENTALS", "1")
        assert math.isnan(ex._fundamental_features(df, as_of=as_of)["pe_ratio"])

        # A legacy panel with no axis still reads the (leaky) period-end, so a
        # pre-re-ingest training run degrades rather than losing all 52 features.
        legacy = df.drop(columns=["available_date"])
        assert ex._fundamental_features(legacy, as_of=as_of)["pe_ratio"] == 15.0


class TestFlag:
    def test_flag_off_by_default(self, monkeypatch):
        monkeypatch.delenv("SIBYL_PIT_FUNDAMENTALS", raising=False)
        assert pit_fundamentals_enabled() is False

    def test_flag_on_when_truthy(self, monkeypatch):
        monkeypatch.setenv("SIBYL_PIT_FUNDAMENTALS", "1")
        assert pit_fundamentals_enabled() is True
        monkeypatch.setenv("SIBYL_PIT_FUNDAMENTALS", "true")
        assert pit_fundamentals_enabled() is True

    def test_flag_off_when_junk(self, monkeypatch):
        monkeypatch.setenv("SIBYL_PIT_FUNDAMENTALS", "no")
        assert pit_fundamentals_enabled() is False
