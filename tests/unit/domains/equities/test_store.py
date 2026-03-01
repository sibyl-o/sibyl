"""Tests for EquityDataStore."""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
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
        df = pd.DataFrame({
            "date": pd.to_datetime(["2026-01-01", "2026-01-02"], utc=True),
            "open": [150.0, 151.0],
            "high": [155.0, 156.0],
            "low": [148.0, 149.0],
            "close": [153.0, 154.0],
            "volume": [1e6, 1.2e6],
            "vwap": [152.0, 153.5],
        })
        store.save_prices("AAPL", df)
        loaded = store.load_prices("AAPL")
        assert len(loaded) == 2
        assert loaded["close"].iloc[0] == 153.0

    def test_empty_load(self, store: EquityDataStore) -> None:
        loaded = store.load_prices("NONEXISTENT")
        assert loaded.empty
        assert "date" in loaded.columns

    def test_merge_save_deduplicates(self, store: EquityDataStore) -> None:
        df1 = pd.DataFrame({
            "date": pd.to_datetime(["2026-01-01", "2026-01-02"], utc=True),
            "open": [150.0, 151.0],
            "high": [155.0, 156.0],
            "low": [148.0, 149.0],
            "close": [153.0, 154.0],
            "volume": [1e6, 1.2e6],
            "vwap": [152.0, 153.5],
        })
        store.save_prices("AAPL", df1)

        # Save again with overlapping date and new data
        df2 = pd.DataFrame({
            "date": pd.to_datetime(["2026-01-02", "2026-01-03"], utc=True),
            "open": [152.0, 155.0],
            "high": [157.0, 160.0],
            "low": [150.0, 153.0],
            "close": [156.0, 158.0],
            "volume": [1.5e6, 2e6],
            "vwap": [154.0, 157.0],
        })
        store.save_prices("AAPL", df2)

        loaded = store.load_prices("AAPL")
        # Should have 3 unique dates, not 4
        assert len(loaded) == 3
        # The overlapping date should use the latest values (keep="last")
        jan02 = loaded[loaded["date"].dt.day == 2].iloc[0]
        assert jan02["close"] == 156.0

    def test_date_filtering_start(self, store: EquityDataStore) -> None:
        df = pd.DataFrame({
            "date": pd.to_datetime(
                ["2026-01-01", "2026-01-02", "2026-01-03"], utc=True,
            ),
            "open": [150.0, 151.0, 152.0],
            "high": [155.0, 156.0, 157.0],
            "low": [148.0, 149.0, 150.0],
            "close": [153.0, 154.0, 155.0],
            "volume": [1e6, 1.2e6, 1.3e6],
            "vwap": [152.0, 153.5, 154.5],
        })
        store.save_prices("AAPL", df)

        loaded = store.load_prices(
            "AAPL",
            start=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        assert len(loaded) == 2

    def test_date_filtering_end(self, store: EquityDataStore) -> None:
        df = pd.DataFrame({
            "date": pd.to_datetime(
                ["2026-01-01", "2026-01-02", "2026-01-03"], utc=True,
            ),
            "open": [150.0, 151.0, 152.0],
            "high": [155.0, 156.0, 157.0],
            "low": [148.0, 149.0, 150.0],
            "close": [153.0, 154.0, 155.0],
            "volume": [1e6, 1.2e6, 1.3e6],
            "vwap": [152.0, 153.5, 154.5],
        })
        store.save_prices("AAPL", df)

        loaded = store.load_prices(
            "AAPL",
            end=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        assert len(loaded) == 2

    def test_ticker_case_insensitive(self, store: EquityDataStore) -> None:
        df = pd.DataFrame({
            "date": pd.to_datetime(["2026-01-01"], utc=True),
            "open": [150.0], "high": [155.0], "low": [148.0],
            "close": [153.0], "volume": [1e6], "vwap": [152.0],
        })
        store.save_prices("aapl", df)
        loaded = store.load_prices("AAPL")
        assert len(loaded) == 1


# ------------------------------------------------------------------ #
#  Fundamentals                                                       #
# ------------------------------------------------------------------ #


class TestFundamentals:
    def test_save_load_roundtrip(self, store: EquityDataStore) -> None:
        df = pd.DataFrame({
            "date": pd.to_datetime(["2026-01-01"], utc=True),
            "pe": [25.0], "pb": [5.0], "ps": [8.0], "ev_ebitda": [15.0],
            "roe": [0.35], "roa": [0.15], "debt_to_equity": [1.2],
            "current_ratio": [1.5], "gross_margin": [0.42],
            "operating_margin": [0.3], "net_margin": [0.25],
            "dividend_yield": [0.006], "payout_ratio": [0.2],
        })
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
        df = pd.DataFrame({
            "date": pd.to_datetime(["2026-01-15"], utc=True),
            "ticker": ["AAPL"],
            "analysis_type": ["llm"],
            "signal": [0.72],
            "confidence": [0.85],
            "text": ["Strong moat"],
        })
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
        df = pd.DataFrame({
            "date": pd.to_datetime(["2026-01-10"], utc=True),
            "insider_name": ["Tim Cook"],
            "title": ["CEO"],
            "transaction_type": ["buy"],
            "shares": [10000.0],
            "price": [185.0],
            "value": [1_850_000.0],
            "shares_owned_after": [500_000.0],
        })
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
        df = pd.DataFrame({
            "date": pd.to_datetime(["2026-01-28"], utc=True),
            "eps_estimated": [1.50],
            "eps_actual": [1.65],
            "surprise_pct": [10.0],
            "revenue_estimated": [1.2e11],
            "revenue_actual": [1.25e11],
        })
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
        df = pd.DataFrame({
            "date": pd.to_datetime(["2026-01-01"], utc=True),
            "open": [150.0], "high": [155.0], "low": [148.0],
            "close": [153.0], "volume": [1e6], "vwap": [152.0],
        })
        store.save_prices("AAPL", df)
        assert store.has_data("AAPL", "prices")
        assert not store.has_data("AAPL", "fundamentals")

    def test_invalid_data_type_raises(self, store: EquityDataStore) -> None:
        with pytest.raises(ValueError, match="Unknown data_type"):
            store.has_data("AAPL", "invalid_type")

    def test_save_returns_row_count(self, store: EquityDataStore) -> None:
        df = pd.DataFrame({
            "date": pd.to_datetime(["2026-01-01", "2026-01-02"], utc=True),
            "open": [150.0, 151.0],
            "high": [155.0, 156.0],
            "low": [148.0, 149.0],
            "close": [153.0, 154.0],
            "volume": [1e6, 1.2e6],
            "vwap": [152.0, 153.5],
        })
        count = store.save_prices("AAPL", df)
        assert count == 2

    def test_save_empty_returns_zero(self, store: EquityDataStore) -> None:
        df = pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume", "vwap"])
        count = store.save_prices("AAPL", df)
        assert count == 0
