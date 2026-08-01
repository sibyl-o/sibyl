"""Tests for EquityDataStore."""

from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd
import pytest

from sibyl.domains.equities.data.store import EquityDataStore


@pytest.fixture
def store(tmp_path) -> EquityDataStore:
    return EquityDataStore(data_dir=str(tmp_path / "equities"))


# ------------------------------------------------------------------ #
#  Initialization                                                     #
# ------------------------------------------------------------------ #


class TestInit:
    def test_creates_data_directory(self, tmp_path) -> None:
        data_dir = tmp_path / "equities_test"
        assert not data_dir.exists()
        EquityDataStore(data_dir=str(data_dir))
        assert data_dir.exists()

    def test_data_dir_property(self, store: EquityDataStore) -> None:
        assert store.data_dir.exists()


# ------------------------------------------------------------------ #
#  Prices                                                             #
# ------------------------------------------------------------------ #


class TestPrices:
    def test_save_load_roundtrip(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01", "2026-01-02"], utc=True),
                "open": [150.0, 151.0],
                "high": [155.0, 156.0],
                "low": [148.0, 149.0],
                "close": [153.0, 154.0],
                "volume": [1e6, 1.2e6],
                "vwap": [152.0, 153.5],
            }
        )
        store.save_prices("AAPL", df)
        loaded = store.load_prices("AAPL")
        assert len(loaded) == 2
        assert loaded["close"].iloc[0] == 153.0

    def test_empty_load(self, store: EquityDataStore) -> None:
        loaded = store.load_prices("NONEXISTENT")
        assert loaded.empty
        assert "date" in loaded.columns

    def test_merge_save_deduplicates(self, store: EquityDataStore) -> None:
        df1 = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01", "2026-01-02"], utc=True),
                "open": [150.0, 151.0],
                "high": [155.0, 156.0],
                "low": [148.0, 149.0],
                "close": [153.0, 154.0],
                "volume": [1e6, 1.2e6],
                "vwap": [152.0, 153.5],
            }
        )
        store.save_prices("AAPL", df1)

        # Save again with overlapping date and new data
        df2 = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-02", "2026-01-03"], utc=True),
                "open": [152.0, 155.0],
                "high": [157.0, 160.0],
                "low": [150.0, 153.0],
                "close": [156.0, 158.0],
                "volume": [1.5e6, 2e6],
                "vwap": [154.0, 157.0],
            }
        )
        store.save_prices("AAPL", df2)

        loaded = store.load_prices("AAPL")
        # Should have 3 unique dates, not 4
        assert len(loaded) == 3
        # The overlapping date should use the latest values (keep="last")
        jan02 = loaded[loaded["date"].dt.day == 2].iloc[0]
        assert jan02["close"] == 156.0

    def test_overwrite_replaces_not_merges(self, store: EquityDataStore) -> None:
        """overwrite=True must REPLACE the file, not merge — so a full-history
        repair re-ingest cannot leave a stale/mis-scaled prefix behind (the
        merge path keeps out-of-frame rows and would preserve a corrupt prefix).
        """
        # Seed a corrupt prefix: a Jan-01 row at a ~4x-wrong scale (a "seam")
        # plus a correctly-scaled Jan-02 row.
        corrupt = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01", "2026-01-02"], utc=True),
                "open": [600.0, 151.0],
                "high": [610.0, 156.0],
                "low": [590.0, 149.0],
                "close": [612.0, 154.0],  # 612 == the ~4x-wrong prefix value
                "volume": [1e6, 1.2e6],
                "vwap": [605.0, 153.5],
            }
        )
        store.save_prices("CRWD", corrupt)

        # Clean full-history re-fetch (Jan-02, Jan-03) — the Jan-01 prefix is
        # deliberately absent; the repair series is the sole source of truth.
        clean = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-02", "2026-01-03"], utc=True),
                "open": [151.0, 155.0],
                "high": [156.0, 160.0],
                "low": [149.0, 153.0],
                "close": [154.0, 158.0],
                "volume": [1.2e6, 2e6],
                "vwap": [153.5, 157.0],
            }
        )
        store.save_prices("CRWD", clean, overwrite=True)

        loaded = store.load_prices("CRWD").sort_values("date").reset_index(drop=True)
        # The corrupt Jan-01 prefix is GONE — a merge would have kept it.
        assert list(loaded["date"].dt.strftime("%Y-%m-%d")) == ["2026-01-02", "2026-01-03"]
        assert loaded["close"].tolist() == [154.0, 158.0]

    def test_overwrite_dedups_incoming_frame(self, store: EquityDataStore) -> None:
        """A paginated fetch can repeat a boundary bar; overwrite still dedups
        by date (keep='last') and sorts."""
        dup = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-03", "2026-01-02", "2026-01-02"], utc=True),
                "open": [155.0, 151.0, 151.5],
                "high": [160.0, 156.0, 156.5],
                "low": [153.0, 149.0, 149.5],
                "close": [158.0, 154.0, 154.9],  # last Jan-02 wins
                "volume": [2e6, 1.2e6, 1.3e6],
                "vwap": [157.0, 153.5, 153.9],
            }
        )
        store.save_prices("CRWD", dup, overwrite=True)

        loaded = store.load_prices("CRWD").sort_values("date").reset_index(drop=True)
        assert list(loaded["date"].dt.strftime("%Y-%m-%d")) == ["2026-01-02", "2026-01-03"]
        assert loaded["close"].tolist() == [154.9, 158.0]

    def test_date_filtering_start(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(
                    ["2026-01-01", "2026-01-02", "2026-01-03"],
                    utc=True,
                ),
                "open": [150.0, 151.0, 152.0],
                "high": [155.0, 156.0, 157.0],
                "low": [148.0, 149.0, 150.0],
                "close": [153.0, 154.0, 155.0],
                "volume": [1e6, 1.2e6, 1.3e6],
                "vwap": [152.0, 153.5, 154.5],
            }
        )
        store.save_prices("AAPL", df)

        loaded = store.load_prices(
            "AAPL",
            start=datetime(2026, 1, 2, tzinfo=UTC),
        )
        assert len(loaded) == 2

    def test_date_filtering_end(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(
                    ["2026-01-01", "2026-01-02", "2026-01-03"],
                    utc=True,
                ),
                "open": [150.0, 151.0, 152.0],
                "high": [155.0, 156.0, 157.0],
                "low": [148.0, 149.0, 150.0],
                "close": [153.0, 154.0, 155.0],
                "volume": [1e6, 1.2e6, 1.3e6],
                "vwap": [152.0, 153.5, 154.5],
            }
        )
        store.save_prices("AAPL", df)

        loaded = store.load_prices(
            "AAPL",
            end=datetime(2026, 1, 2, tzinfo=UTC),
        )
        assert len(loaded) == 2

    def test_ticker_case_insensitive(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"], utc=True),
                "open": [150.0],
                "high": [155.0],
                "low": [148.0],
                "close": [153.0],
                "volume": [1e6],
                "vwap": [152.0],
            }
        )
        store.save_prices("aapl", df)
        loaded = store.load_prices("AAPL")
        assert len(loaded) == 1


# ------------------------------------------------------------------ #
#  Fundamentals                                                       #
# ------------------------------------------------------------------ #


class TestFundamentals:
    def test_save_load_roundtrip(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"], utc=True),
                "pe": [25.0],
                "pb": [5.0],
                "ps": [8.0],
                "ev_ebitda": [15.0],
                "roe": [0.35],
                "roa": [0.15],
                "debt_to_equity": [1.2],
                "current_ratio": [1.5],
                "gross_margin": [0.42],
                "operating_margin": [0.3],
                "net_margin": [0.25],
                "dividend_yield": [0.006],
                "payout_ratio": [0.2],
            }
        )
        store.save_fundamentals("AAPL", df)
        loaded = store.load_fundamentals("AAPL")
        assert len(loaded) == 1
        assert loaded["pe"].iloc[0] == 25.0

    def test_empty_load(self, store: EquityDataStore) -> None:
        loaded = store.load_fundamentals("NONEXISTENT")
        assert loaded.empty


# ------------------------------------------------------------------ #
#  Analyses                                                           #
# ------------------------------------------------------------------ #


class TestAnalyses:
    def test_save_load_roundtrip(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-15"], utc=True),
                "ticker": ["AAPL"],
                "analysis_type": ["llm"],
                "signal": [0.72],
                "confidence": [0.85],
                "text": ["Strong moat"],
            }
        )
        store.save_analyses("AAPL", df)
        loaded = store.load_analyses("AAPL")
        assert len(loaded) == 1
        assert loaded["signal"].iloc[0] == pytest.approx(0.72)

    def test_empty_load(self, store: EquityDataStore) -> None:
        loaded = store.load_analyses("NONEXISTENT")
        assert loaded.empty


# ------------------------------------------------------------------ #
#  Insider transactions                                               #
# ------------------------------------------------------------------ #


class TestInsiderTxns:
    def test_save_load_roundtrip(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-10"], utc=True),
                "insider_name": ["Tim Cook"],
                "title": ["CEO"],
                "transaction_type": ["buy"],
                "shares": [10000.0],
                "price": [185.0],
                "value": [1_850_000.0],
                "shares_owned_after": [500_000.0],
            }
        )
        store.save_insider_txns("AAPL", df)
        loaded = store.load_insider_txns("AAPL")
        assert len(loaded) == 1
        assert loaded["insider_name"].iloc[0] == "Tim Cook"

    def test_empty_load(self, store: EquityDataStore) -> None:
        loaded = store.load_insider_txns("NONEXISTENT")
        assert loaded.empty


# ------------------------------------------------------------------ #
#  Earnings                                                           #
# ------------------------------------------------------------------ #


class TestEarnings:
    def test_save_load_roundtrip(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-28"], utc=True),
                "eps_estimated": [1.50],
                "eps_actual": [1.65],
                "surprise_pct": [10.0],
                "revenue_estimated": [1.2e11],
                "revenue_actual": [1.25e11],
            }
        )
        store.save_earnings("AAPL", df)
        loaded = store.load_earnings("AAPL")
        assert len(loaded) == 1
        assert loaded["eps_actual"].iloc[0] == pytest.approx(1.65)

    def test_empty_load(self, store: EquityDataStore) -> None:
        loaded = store.load_earnings("NONEXISTENT")
        assert loaded.empty


# ------------------------------------------------------------------ #
#  has_data()                                                         #
# ------------------------------------------------------------------ #


class TestHasData:
    def test_no_data(self, store: EquityDataStore) -> None:
        assert not store.has_data("AAPL", "prices")
        assert not store.has_data("AAPL", "fundamentals")
        assert not store.has_data("AAPL", "analyses")
        assert not store.has_data("AAPL", "insider")
        assert not store.has_data("AAPL", "earnings")

    def test_with_prices(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"], utc=True),
                "open": [150.0],
                "high": [155.0],
                "low": [148.0],
                "close": [153.0],
                "volume": [1e6],
                "vwap": [152.0],
            }
        )
        store.save_prices("AAPL", df)
        assert store.has_data("AAPL", "prices")
        assert not store.has_data("AAPL", "fundamentals")

    def test_invalid_data_type_raises(self, store: EquityDataStore) -> None:
        with pytest.raises(ValueError, match="Unknown data_type"):
            store.has_data("AAPL", "invalid_type")

    def test_save_returns_row_count(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01", "2026-01-02"], utc=True),
                "open": [150.0, 151.0],
                "high": [155.0, 156.0],
                "low": [148.0, 149.0],
                "close": [153.0, 154.0],
                "volume": [1e6, 1.2e6],
                "vwap": [152.0, 153.5],
            }
        )
        count = store.save_prices("AAPL", df)
        assert count == 2

    def test_save_empty_returns_zero(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume", "vwap"])
        count = store.save_prices("AAPL", df)
        assert count == 0

    def test_has_data_new_types(self, store: EquityDataStore) -> None:
        for dt in (
            "news",
            "institutional",
            "short_interest",
            "estimates",
            "filings",
            "transcripts",
            "options_flow",
            "congressional",
        ):
            assert not store.has_data("AAPL", dt)


# ------------------------------------------------------------------ #
#  News                                                                #
# ------------------------------------------------------------------ #


class TestNews:
    def test_save_load_roundtrip(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-02-15"], utc=True),
                "title": ["AAPL beats earnings"],
                "source": ["Reuters"],
                "description": ["Strong Q4 results"],
                "sentiment": [1.0],
                "keywords": ["earnings,tech"],
            }
        )
        store.save_news("AAPL", df)
        loaded = store.load_news("AAPL")
        assert len(loaded) == 1
        assert loaded["sentiment"].iloc[0] == 1.0

    def test_empty_load(self, store: EquityDataStore) -> None:
        loaded = store.load_news("NONEXISTENT")
        assert loaded.empty


# ------------------------------------------------------------------ #
#  Institutional                                                       #
# ------------------------------------------------------------------ #


class TestInstitutional:
    def test_save_load_roundtrip(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2025-12-31"], utc=True),
                "institution_count": [120],
                "shares_held_total": [50_000_000],
                "shares_change_pct": [5.0],
                "top10_concentration": [0.45],
            }
        )
        store.save_institutional("AAPL", df)
        loaded = store.load_institutional("AAPL")
        assert len(loaded) == 1
        assert loaded["institution_count"].iloc[0] == 120

    def test_empty_load(self, store: EquityDataStore) -> None:
        loaded = store.load_institutional("NONEXISTENT")
        assert loaded.empty


# ------------------------------------------------------------------ #
#  Short Interest                                                      #
# ------------------------------------------------------------------ #


class TestShortInterest:
    def test_save_load_roundtrip(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-02-15"], utc=True),
                "short_interest": [10_000_000],
                "short_pct_float": [10.0],
                "days_to_cover": [2.0],
                "short_change_pct": [5.0],
            }
        )
        store.save_short_interest("AAPL", df)
        loaded = store.load_short_interest("AAPL")
        assert len(loaded) == 1
        assert loaded["short_pct_float"].iloc[0] == 10.0

    def test_empty_load(self, store: EquityDataStore) -> None:
        loaded = store.load_short_interest("NONEXISTENT")
        assert loaded.empty


# ------------------------------------------------------------------ #
#  Estimates                                                           #
# ------------------------------------------------------------------ #


class TestEstimates:
    def test_save_load_roundtrip(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-03-01"], utc=True),
                "estimated_eps_avg": [2.05],
                "estimated_revenue_avg": [1.1e11],
                "number_of_analysts": [32],
                "eps_revision_pct": [3.5],
            }
        )
        store.save_estimates("AAPL", df)
        loaded = store.load_estimates("AAPL")
        assert len(loaded) == 1
        assert loaded["eps_revision_pct"].iloc[0] == pytest.approx(3.5)

    def test_empty_load(self, store: EquityDataStore) -> None:
        loaded = store.load_estimates("NONEXISTENT")
        assert loaded.empty


# ------------------------------------------------------------------ #
#  Filing Metadata                                                     #
# ------------------------------------------------------------------ #


class TestFilingMeta:
    def test_save_load_roundtrip(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2025-11-01"], utc=True),
                "form_type": ["10-K"],
                "accession_number": ["0001-23-456"],
                "primary_document_url": ["https://sec.gov/example"],
            }
        )
        store.save_filing_meta("AAPL", df)
        loaded = store.load_filing_meta("AAPL")
        assert len(loaded) == 1
        assert loaded["form_type"].iloc[0] == "10-K"

    def test_empty_load(self, store: EquityDataStore) -> None:
        loaded = store.load_filing_meta("NONEXISTENT")
        assert loaded.empty


# ------------------------------------------------------------------ #
#  Transcripts                                                         #
# ------------------------------------------------------------------ #


class TestTranscripts:
    def test_save_load_roundtrip(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2025-10-28"], utc=True),
                "quarter": [4],
                "year": [2025],
                "text": ["Good morning, welcome to our Q4 call..."],
            }
        )
        store.save_transcripts("AAPL", df)
        loaded = store.load_transcripts("AAPL")
        assert len(loaded) == 1
        assert loaded["quarter"].iloc[0] == 4

    def test_empty_load(self, store: EquityDataStore) -> None:
        loaded = store.load_transcripts("NONEXISTENT")
        assert loaded.empty


# ------------------------------------------------------------------ #
#  Options Flow                                                        #
# ------------------------------------------------------------------ #


class TestOptionsFlow:
    def test_save_load_roundtrip(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-02-28"], utc=True),
                "put_call_ratio": [0.8],
                "iv_percentile": [0.65],
                "unusual_volume_flag": [1],
                "options_volume_ratio": [50000],
            }
        )
        store.save_options_flow("AAPL", df)
        loaded = store.load_options_flow("AAPL")
        assert len(loaded) == 1
        assert loaded["put_call_ratio"].iloc[0] == pytest.approx(0.8)

    def test_empty_load(self, store: EquityDataStore) -> None:
        loaded = store.load_options_flow("NONEXISTENT")
        assert loaded.empty


# ------------------------------------------------------------------ #
#  Congressional                                                       #
# ------------------------------------------------------------------ #


class TestCongressional:
    def test_save_load_roundtrip(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-02-01"], utc=True),
                "representative": ["Nancy Pelosi"],
                "chamber": ["house"],
                "transaction_type": ["purchase"],
                "amount_range": ["$1,000,001 - $5,000,000"],
            }
        )
        store.save_congressional("AAPL", df)
        loaded = store.load_congressional("AAPL")
        assert len(loaded) == 1
        assert loaded["representative"].iloc[0] == "Nancy Pelosi"

    def test_empty_load(self, store: EquityDataStore) -> None:
        loaded = store.load_congressional("NONEXISTENT")
        assert loaded.empty


def test_backup_prices_copies_existing(tmp_path):
    """backup_prices copies the existing parquet to a timestamped .bak sidecar."""
    from sibyl.domains.equities.data.store import EquityDataStore

    store = EquityDataStore(data_dir=str(tmp_path))
    df = pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-01-02", "2026-01-03"], utc=True),
            "open": [151.0, 155.0],
            "high": [156.0, 160.0],
            "low": [149.0, 153.0],
            "close": [154.0, 158.0],
            "volume": [1.2e6, 2e6],
            "vwap": [153.5, 157.0],
        }
    )
    store.save_prices("CRWD", df)
    bak = store.backup_prices("CRWD")
    assert bak is not None and bak.exists()
    assert bak.name.startswith("CRWD.parquet.bak.")
    # The backup is a faithful copy of the current series.
    assert pd.read_parquet(bak)["close"].tolist() == [154.0, 158.0]


def test_backup_prices_none_when_absent(tmp_path):
    from sibyl.domains.equities.data.store import EquityDataStore

    store = EquityDataStore(data_dir=str(tmp_path))
    assert store.backup_prices("NOPE") is None


# ------------------------------------------------------------------ #
#  Delisting feed + price freshness (dead-vs-stale discrimination)     #
# ------------------------------------------------------------------ #


def _fmp_delisted_frame() -> pd.DataFrame:
    """A slice shaped exactly like FMP ``/stable/delisted-companies``."""
    return pd.DataFrame(
        {
            "symbol": ["MRO", "JNPR", "NODATE"],
            "companyName": ["Marathon Oil", "Juniper Networks", "Mystery Co"],
            "exchange": ["NYSE", "NYSE", "NASDAQ"],
            "ipoDate": ["1962-01-02", "1999-06-25", "2001-01-01"],
            "delistedDate": ["2024-11-22", "2025-07-02", None],
        }
    )


class TestDelistingFeed:
    def test_round_trip(self, store) -> None:
        n = store.save_delistings(_fmp_delisted_frame())
        assert n == 3
        loaded = store.load_delistings()
        assert set(loaded["symbol"]) == {"MRO", "JNPR", "NODATE"}
        assert "delistedDate" in loaded.columns

    def test_load_empty_when_never_fetched(self, store) -> None:
        assert store.load_delistings().empty

    def test_delisted_map_parses_dates(self, store) -> None:
        from datetime import date

        store.save_delistings(_fmp_delisted_frame())
        m = store.delisted_map()
        assert m["MRO"] == date(2024, 11, 22)
        assert m["JNPR"] == date(2025, 7, 2)

    def test_as_of_is_point_in_time(self, store) -> None:
        """A delisting that happens AFTER the reference date must not apply —
        otherwise a backtest drops a name that was still trading."""
        from datetime import date

        store.save_delistings(_fmp_delisted_frame())
        m = store.delisted_map(as_of=date(2025, 1, 1))
        assert "MRO" in m  # delisted 2024-11-22, before the reference
        assert "JNPR" not in m  # delisted 2025-07-02, after the reference

    def test_dateless_rows_only_in_the_live_view(self, store) -> None:
        """A feed row with no ``delistedDate`` is still an affirmative vendor
        statement, so it counts for the live view — but it cannot be placed on a
        timeline, so a point-in-time query must not use it."""
        from datetime import date

        store.save_delistings(_fmp_delisted_frame())
        assert "NODATE" in store.delisted_map()
        assert "NODATE" not in store.delisted_map(as_of=date(2026, 1, 1))

    def test_resave_dedups_on_symbol(self, store) -> None:
        from datetime import date

        store.save_delistings(_fmp_delisted_frame())
        store.save_delistings(
            pd.DataFrame(
                {
                    "symbol": ["MRO"],
                    "companyName": ["Marathon Oil"],
                    "exchange": ["NYSE"],
                    # A DIFFERENT ipoDate: deduping on anything but `symbol`
                    # would append a 4th row instead of correcting MRO's.
                    "ipoDate": ["1990-03-04"],
                    "delistedDate": ["2024-11-25"],
                }
            )
        )
        assert len(store.load_delistings()) == 3
        assert store.delisted_map()["MRO"] == date(2024, 11, 25)


class TestPriceFreshness:
    def _write(self, store, ticker, dates) -> None:
        store.save_prices(
            ticker,
            pd.DataFrame(
                {
                    "date": pd.to_datetime(dates, utc=True),
                    "open": [1.0] * len(dates),
                    "high": [1.0] * len(dates),
                    "low": [1.0] * len(dates),
                    "close": [1.0] * len(dates),
                    "volume": [1.0] * len(dates),
                    "vwap": [1.0] * len(dates),
                }
            ),
        )

    def test_returns_newest_bar_per_ticker(self, store) -> None:
        from datetime import date

        self._write(store, "AAPL", ["2026-07-28", "2026-07-31"])
        self._write(store, "MRO", ["2024-11-20", "2024-11-22"])
        out = store.price_freshness(["AAPL", "MRO"])
        assert out["AAPL"] == date(2026, 7, 31)
        assert out["MRO"] == date(2024, 11, 22)

    def test_missing_file_is_none_not_an_error(self, store) -> None:
        assert store.price_freshness(["GHOST"]) == {"GHOST": None}

    def test_unsorted_file_still_yields_the_max(self, store) -> None:
        """Written straight to the parquet path, BYPASSING ``_save_df`` (which
        sorts on the way in) — otherwise "unsorted" is untestable and a
        last-row read would pass by accident."""
        from datetime import date

        path = store._price_path("ZZ")
        path.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(
            {
                "date": pd.to_datetime(
                    ["2026-07-31", "2026-01-02", "2026-04-04"], utc=True
                ),
                "open": [1.0, 1.0, 1.0],
                "high": [1.0, 1.0, 1.0],
                "low": [1.0, 1.0, 1.0],
                "close": [1.0, 1.0, 1.0],
                "volume": [1.0, 1.0, 1.0],
                "vwap": [1.0, 1.0, 1.0],
            }
        ).to_parquet(path, index=False)
        assert store.price_freshness(["ZZ"])["ZZ"] == date(2026, 7, 31)
