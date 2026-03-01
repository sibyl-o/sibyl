"""Parquet-based storage for equity data.

Stores price, fundamental, analysis, insider transaction, and earnings
data as parquet files in a configurable directory. Follows the
CryptoDataStore pattern: merge-save with dedup by timestamp.

Usage:
    store = EquityDataStore("data/equities")
    store.save_prices("AAPL", df)
    df = store.load_prices("AAPL")
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

_PRICE_COLS = ["date", "open", "high", "low", "close", "volume", "vwap"]
_FUNDAMENTAL_COLS = [
    "date", "pe", "pb", "ps", "ev_ebitda", "roe", "roa",
    "debt_to_equity", "current_ratio", "gross_margin", "operating_margin",
    "net_margin", "dividend_yield", "payout_ratio",
]
_ANALYSIS_COLS = ["date", "ticker", "analysis_type", "signal", "confidence", "text"]
_INSIDER_COLS = [
    "date", "insider_name", "title", "transaction_type",
    "shares", "price", "value", "shares_owned_after",
]
_EARNINGS_COLS = [
    "date", "eps_estimated", "eps_actual", "surprise_pct",
    "revenue_estimated", "revenue_actual",
]


class EquityDataStore:
    """Read/write equity data as parquet files."""

    def __init__(self, data_dir: str | Path = "data/equities") -> None:
        self._dir = Path(data_dir)
        self._dir.mkdir(parents=True, exist_ok=True)

    @property
    def data_dir(self) -> Path:
        """Return the data directory path."""
        return self._dir

    # ── Generic parquet helpers ────────────────────────────

    def _save_df(
        self, path: Path, new_df: pd.DataFrame, dedup_col: str = "date",
    ) -> int:
        """Merge-save a DataFrame to parquet, deduplicating by dedup_col."""
        if new_df.empty:
            return 0

        new_df[dedup_col] = pd.to_datetime(new_df[dedup_col], utc=True)

        if path.exists():
            existing = pd.read_parquet(path)
            combined = pd.concat([existing, new_df], ignore_index=True)
            combined = combined.drop_duplicates(subset=[dedup_col], keep="last")
            combined = combined.sort_values(dedup_col).reset_index(drop=True)
        else:
            combined = new_df.sort_values(dedup_col).reset_index(drop=True)

        path.parent.mkdir(parents=True, exist_ok=True)
        combined.to_parquet(path, index=False)
        logger.info("Saved %d rows to %s", len(combined), path)
        return len(combined)

    def _load_df(
        self,
        path: Path,
        columns: list[str],
        start: datetime | None = None,
        end: datetime | None = None,
        date_col: str = "date",
    ) -> pd.DataFrame:
        """Load a parquet file with optional time filtering."""
        if not path.exists():
            return pd.DataFrame(columns=columns)

        df = pd.read_parquet(path)
        df[date_col] = pd.to_datetime(df[date_col], utc=True)

        if start is not None:
            start_ts = pd.Timestamp(start)
            if start_ts.tzinfo is None and df[date_col].dt.tz is not None:
                start_ts = start_ts.tz_localize("UTC")
            df = df[df[date_col] >= start_ts]
        if end is not None:
            end_ts = pd.Timestamp(end)
            if end_ts.tzinfo is None and df[date_col].dt.tz is not None:
                end_ts = end_ts.tz_localize("UTC")
            df = df[df[date_col] <= end_ts]

        return df.reset_index(drop=True)

    # ── Prices ─────────────────────────────────────────────

    def _price_path(self, ticker: str) -> Path:
        return self._dir / "prices" / f"{ticker.upper()}.parquet"

    def save_prices(self, ticker: str, df: pd.DataFrame) -> int:
        """Save daily OHLCV prices, returns total rows."""
        return self._save_df(self._price_path(ticker), df)

    def load_prices(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load daily prices. Columns: date, open, high, low, close, volume, vwap."""
        return self._load_df(self._price_path(ticker), _PRICE_COLS, start, end)

    # ── Fundamentals ───────────────────────────────────────

    def _fundamental_path(self, ticker: str) -> Path:
        return self._dir / "fundamentals" / f"{ticker.upper()}.parquet"

    def save_fundamentals(self, ticker: str, df: pd.DataFrame) -> int:
        """Save fundamental ratios, returns total rows."""
        return self._save_df(self._fundamental_path(ticker), df)

    def load_fundamentals(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load fundamental data. Columns: date, pe, pb, ps, ev_ebitda, roe, roa, ..."""
        return self._load_df(
            self._fundamental_path(ticker), _FUNDAMENTAL_COLS, start, end,
        )

    # ── Analyses (LLM / Claude) ────────────────────────────

    def _analysis_path(self, ticker: str) -> Path:
        return self._dir / "analyses" / f"{ticker.upper()}.parquet"

    def save_analyses(self, ticker: str, df: pd.DataFrame) -> int:
        """Save analysis results (e.g. LLM-generated), returns total rows."""
        return self._save_df(self._analysis_path(ticker), df)

    def load_analyses(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load analyses. Columns: date, ticker, analysis_type, signal, confidence, text."""
        return self._load_df(
            self._analysis_path(ticker), _ANALYSIS_COLS, start, end,
        )

    # ── Insider transactions ───────────────────────────────

    def _insider_path(self, ticker: str) -> Path:
        return self._dir / "insider" / f"{ticker.upper()}.parquet"

    def save_insider_txns(self, ticker: str, df: pd.DataFrame) -> int:
        """Save insider transaction data, returns total rows."""
        return self._save_df(self._insider_path(ticker), df)

    def load_insider_txns(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load insider transactions. Columns: date, insider_name, title, ..."""
        return self._load_df(
            self._insider_path(ticker), _INSIDER_COLS, start, end,
        )

    # ── Earnings ───────────────────────────────────────────

    def _earnings_path(self, ticker: str) -> Path:
        return self._dir / "earnings" / f"{ticker.upper()}.parquet"

    def save_earnings(self, ticker: str, df: pd.DataFrame) -> int:
        """Save earnings history, returns total rows."""
        return self._save_df(self._earnings_path(ticker), df)

    def load_earnings(
        self,
        ticker: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load earnings. Columns: date, eps_estimated, eps_actual, surprise_pct, ..."""
        return self._load_df(
            self._earnings_path(ticker), _EARNINGS_COLS, start, end,
        )

    # ── Utility ────────────────────────────────────────────

    def has_data(self, ticker: str, data_type: str) -> bool:
        """Check if data exists for a ticker and data type.

        Args:
            ticker: Stock ticker symbol.
            data_type: One of "prices", "fundamentals", "analyses",
                       "insider", "earnings".
        """
        path_map = {
            "prices": self._price_path,
            "fundamentals": self._fundamental_path,
            "analyses": self._analysis_path,
            "insider": self._insider_path,
            "earnings": self._earnings_path,
        }
        path_fn = path_map.get(data_type)
        if path_fn is None:
            raise ValueError(
                f"Unknown data_type: {data_type!r}. "
                f"Valid: {list(path_map)}"
            )
        return path_fn(ticker).exists()
