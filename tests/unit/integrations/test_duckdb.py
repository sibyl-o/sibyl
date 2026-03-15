"""Tests for DuckDB analytics layer.

Requires duckdb to be installed — tests are skipped if not available.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

duckdb = pytest.importorskip("duckdb")

from sibyl.integrations.duckdb_store import DuckDBQueryEngine  # noqa: E402


def _write_price_parquet(path, n=200, start_price=50000.0):
    """Write synthetic price data to parquet."""
    rng = np.random.default_rng(42)
    price = start_price
    rows = []
    for i in range(n):
        ret = rng.normal(0.001, 0.02)
        price *= 1 + ret
        rows.append(
            {
                "timestamp": datetime(2023, 1, 1, tzinfo=UTC) + timedelta(days=i),
                "open": price * 0.999,
                "high": price * 1.01,
                "low": price * 0.99,
                "close": price,
                "volume": float(rng.uniform(100, 1000)),
            }
        )
    df = pd.DataFrame(rows)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df.to_parquet(path, index=False)
    return df


class TestQueryPrices:
    def test_basic_query(self, tmp_path):
        _write_price_parquet(tmp_path / "BTC_1d.parquet", n=100)
        engine = DuckDBQueryEngine(tmp_path)

        df = engine.query_prices("BTC", "1d")
        assert len(df) == 100
        assert list(df.columns) == ["timestamp", "open", "high", "low", "close", "volume"]
        engine.close()

    def test_predicate_pushdown(self, tmp_path):
        """Date filters should reduce returned rows."""
        _write_price_parquet(tmp_path / "BTC_1d.parquet", n=200)
        engine = DuckDBQueryEngine(tmp_path)

        # Only 2023 data: first 365 days start from 2023-01-01
        df = engine.query_prices(
            "BTC",
            "1d",
            start="2023-03-01",
            end="2023-06-01",
        )
        assert len(df) < 200
        assert len(df) > 0
        engine.close()

    def test_missing_file_returns_empty(self, tmp_path):
        engine = DuckDBQueryEngine(tmp_path)
        df = engine.query_prices("XRP", "1d")
        assert len(df) == 0
        engine.close()


class TestQueryPricesAt:
    def test_point_in_time(self, tmp_path):
        _write_price_parquet(tmp_path / "BTC_1d.parquet", n=200)
        engine = DuckDBQueryEngine(tmp_path)

        df = engine.query_prices_at("BTC", "1d", "2023-04-01", lookback_bars=30)
        assert len(df) == 30
        # Should be sorted ascending
        assert df["timestamp"].is_monotonic_increasing
        engine.close()

    def test_lookback_exceeds_data(self, tmp_path):
        """Requesting more bars than available should return all available."""
        _write_price_parquet(tmp_path / "BTC_1d.parquet", n=50)
        engine = DuckDBQueryEngine(tmp_path)

        df = engine.query_prices_at("BTC", "1d", "2023-12-31", lookback_bars=100)
        assert len(df) == 50
        engine.close()


class TestGenerateLabelsBatch:
    def test_label_generation(self, tmp_path):
        _write_price_parquet(tmp_path / "BTC_1d.parquet", n=200)
        engine = DuckDBQueryEngine(tmp_path)

        labels = engine.generate_labels_batch(
            "BTC",
            "1d",
            strike_pcts=[0.95, 1.05],
            expiry_days=[3, 7],
            start_idx=90,
        )

        assert not labels.empty
        assert "label" in labels.columns
        assert "strike_pct" in labels.columns
        assert "expiry_days" in labels.columns
        assert "future_close" in labels.columns
        # Labels should be 0 or 1
        assert set(labels["label"].unique()).issubset({0, 1})
        engine.close()

    def test_label_count_matches_grid(self, tmp_path):
        """Number of labels should be (N - start_idx - max_expiry) × strikes × expiries."""
        _write_price_parquet(tmp_path / "BTC_1d.parquet", n=200)
        engine = DuckDBQueryEngine(tmp_path)

        labels = engine.generate_labels_batch(
            "BTC",
            "1d",
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            start_idx=90,
        )

        # With 200 rows, start_idx=90, max_expiry=7: ~103 valid rows × 2 strikes × 1 expiry
        n_valid = 200 - 90 - 7  # 103 rows
        expected = n_valid * 2 * 1
        assert len(labels) == expected
        engine.close()

    def test_regression_vs_python(self, tmp_path):
        """DuckDB labels should match Python-computed labels."""
        src_df = _write_price_parquet(tmp_path / "BTC_1d.parquet", n=150)
        engine = DuckDBQueryEngine(tmp_path)

        strike_pcts = [0.95, 1.05]
        expiry_days = [3]
        start_idx = 90

        duck_labels = engine.generate_labels_batch(
            "BTC",
            "1d",
            strike_pcts,
            expiry_days,
            start_idx,
        )

        # Python reference
        closes = src_df["close"].values
        py_labels = []
        for i in range(start_idx, len(closes) - 3):
            for pct in strike_pcts:
                future = closes[i + 3]
                label = 1 if future > closes[i] * pct else 0
                py_labels.append(label)

        assert len(duck_labels) == len(py_labels)
        assert list(duck_labels["label"]) == py_labels
        engine.close()


class TestCrossAssetJoin:
    def test_join_two_assets(self, tmp_path):
        _write_price_parquet(tmp_path / "BTC_1d.parquet", n=100)
        _write_price_parquet(tmp_path / "ETH_1d.parquet", n=100, start_price=2700)
        engine = DuckDBQueryEngine(tmp_path)

        df = engine.cross_asset_join("BTC", "ETH", "1d")
        assert len(df) == 100
        assert "btc_close" in df.columns
        assert "eth_close" in df.columns
        engine.close()

    def test_join_with_cutoff(self, tmp_path):
        _write_price_parquet(tmp_path / "BTC_1d.parquet", n=100)
        _write_price_parquet(tmp_path / "ETH_1d.parquet", n=100, start_price=2700)
        engine = DuckDBQueryEngine(tmp_path)

        df = engine.cross_asset_join("BTC", "ETH", "1d", as_of="2023-02-01")
        assert len(df) < 100
        assert len(df) > 0
        engine.close()

    def test_missing_asset_returns_empty(self, tmp_path):
        _write_price_parquet(tmp_path / "BTC_1d.parquet", n=100)
        engine = DuckDBQueryEngine(tmp_path)

        df = engine.cross_asset_join("BTC", "XRP", "1d")
        assert len(df) == 0
        engine.close()


class TestRowCount:
    def test_count(self, tmp_path):
        _write_price_parquet(tmp_path / "BTC_1d.parquet", n=42)
        engine = DuckDBQueryEngine(tmp_path)
        assert engine.row_count("BTC", "1d") == 42
        engine.close()

    def test_missing(self, tmp_path):
        engine = DuckDBQueryEngine(tmp_path)
        assert engine.row_count("XRP", "1d") == 0
        engine.close()


class TestInputValidation:
    """Tests for SQL injection prevention via input validation."""

    def test_asset_rejects_sql_injection(self, tmp_path):
        engine = DuckDBQueryEngine(tmp_path)
        with pytest.raises(ValueError, match="Invalid asset"):
            engine.query_prices("BTC'; DROP TABLE--", "1d")
        engine.close()

    def test_interval_rejects_sql_injection(self, tmp_path):
        engine = DuckDBQueryEngine(tmp_path)
        with pytest.raises(ValueError, match="Invalid interval"):
            engine.query_prices("BTC", "1d' OR '1'='1")
        engine.close()

    def test_asset_rejects_path_traversal(self, tmp_path):
        engine = DuckDBQueryEngine(tmp_path)
        with pytest.raises(ValueError, match="Invalid asset"):
            engine.query_prices("../../../etc/passwd", "1d")
        engine.close()

    def test_asset_rejects_semicolon(self, tmp_path):
        engine = DuckDBQueryEngine(tmp_path)
        with pytest.raises(ValueError, match="Invalid asset"):
            engine.query_prices("BTC;SELECT", "1d")
        engine.close()

    def test_asset_allows_valid_names(self, tmp_path):
        """Valid identifiers should pass validation (file just won't exist)."""
        engine = DuckDBQueryEngine(tmp_path)
        # These should not raise ValueError - just return empty due to missing file
        df = engine.query_prices("BTC", "1d")
        assert len(df) == 0
        df = engine.query_prices("ETH_USDT", "4h")
        assert len(df) == 0
        engine.close()

    def test_supplementary_rejects_injection(self, tmp_path):
        engine = DuckDBQueryEngine(tmp_path)
        with pytest.raises(ValueError, match="Invalid table_type"):
            engine.query_supplementary("funding'; DROP TABLE--", "BTC")
        engine.close()

    def test_supplementary_identifier_rejects_injection(self, tmp_path):
        engine = DuckDBQueryEngine(tmp_path)
        with pytest.raises(ValueError, match="Invalid identifier"):
            engine.query_supplementary("funding", "BTC' OR '1'='1")
        engine.close()

    def test_row_count_rejects_injection(self, tmp_path):
        engine = DuckDBQueryEngine(tmp_path)
        with pytest.raises(ValueError, match="Invalid asset"):
            engine.row_count("BTC'; DROP TABLE--", "1d")
        engine.close()

    def test_cross_asset_rejects_injection(self, tmp_path):
        engine = DuckDBQueryEngine(tmp_path)
        with pytest.raises(ValueError, match="Invalid asset"):
            engine.cross_asset_join("BTC' OR '1'='1", "ETH", "1d")
        engine.close()

    def test_generate_labels_rejects_bad_start_idx(self, tmp_path):
        _write_price_parquet(tmp_path / "BTC_1d.parquet", n=100)
        engine = DuckDBQueryEngine(tmp_path)
        with pytest.raises(ValueError, match="start_idx must be a non-negative integer"):
            engine.generate_labels_batch("BTC", "1d", [0.95], [3], start_idx=-1)
        engine.close()

    def test_generate_labels_rejects_string_start_idx(self, tmp_path):
        _write_price_parquet(tmp_path / "BTC_1d.parquet", n=100)
        engine = DuckDBQueryEngine(tmp_path)
        with pytest.raises(ValueError, match="start_idx must be a non-negative integer"):
            engine.generate_labels_batch("BTC", "1d", [0.95], [3], start_idx="90; DROP TABLE")
        engine.close()

    def test_generate_labels_rejects_bad_expiry_days(self, tmp_path):
        _write_price_parquet(tmp_path / "BTC_1d.parquet", n=100)
        engine = DuckDBQueryEngine(tmp_path)
        with pytest.raises(ValueError, match="expiry_days values must be positive integers"):
            engine.generate_labels_batch("BTC", "1d", [0.95], ["3; DROP TABLE"], start_idx=10)
        engine.close()

    def test_generate_labels_rejects_bad_strike_pcts(self, tmp_path):
        _write_price_parquet(tmp_path / "BTC_1d.parquet", n=100)
        engine = DuckDBQueryEngine(tmp_path)
        with pytest.raises(ValueError, match="strike_pcts values must be numeric"):
            engine.generate_labels_batch("BTC", "1d", ["0.95; DROP TABLE"], [3], start_idx=10)
        engine.close()

    def test_validate_identifier_rejects_empty(self, tmp_path):
        engine = DuckDBQueryEngine(tmp_path)
        with pytest.raises(ValueError, match="Invalid asset"):
            engine.query_prices("", "1d")
        engine.close()

    def test_validate_identifier_rejects_spaces(self, tmp_path):
        engine = DuckDBQueryEngine(tmp_path)
        with pytest.raises(ValueError, match="Invalid asset"):
            engine.query_prices("BTC ETH", "1d")
        engine.close()


class TestSupplementary:
    def test_query_funding(self, tmp_path):
        # Write funding parquet
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(hours=8 * i) for i in range(30)]
        df = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "rate": np.random.default_rng(42).normal(0.0001, 0.0003, 30),
            }
        )
        df.to_parquet(tmp_path / "BTC_funding.parquet", index=False)

        engine = DuckDBQueryEngine(tmp_path)
        result = engine.query_supplementary("funding", "BTC")
        assert len(result) == 30
        assert "rate" in result.columns
        engine.close()

    def test_query_macro(self, tmp_path):
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(20)]
        df = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "value": [13.5 + i * 0.1 for i in range(20)],
            }
        )
        df.to_parquet(tmp_path / "macro_VIXCLS.parquet", index=False)

        engine = DuckDBQueryEngine(tmp_path)
        result = engine.query_supplementary("macro", "VIXCLS")
        assert len(result) == 20
        engine.close()
