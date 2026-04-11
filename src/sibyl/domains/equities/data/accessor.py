"""Point-in-time data accessor — prevents look-ahead bias.

All data access in the equities pipeline MUST go through this class
to ensure no future data leaks into feature computation or backtesting.

Created per audit findings C5, C6, C7, C8, C15 (2026-04-05).
"""

from __future__ import annotations

import logging
from datetime import datetime

import pandas as pd

logger = logging.getLogger(__name__)


class DataAccessor:
    """Enforces point-in-time data access for equities features.

    Every method requires an explicit ``as_of`` timestamp. Data after
    this timestamp is never returned.
    """

    @staticmethod
    def filter_before(
        df: pd.DataFrame,
        as_of: datetime,
        date_col: str = "date",
    ) -> pd.DataFrame:
        """Return rows with date <= as_of, sorted chronologically.

        Returns empty DataFrame if no data available before as_of.
        """
        if df is None or df.empty:
            return pd.DataFrame()

        if date_col not in df.columns:
            logger.warning(
                "DataAccessor: date_col '%s' not in DataFrame (columns: %s) "
                "— returning empty DataFrame (fail-closed)",
                date_col,
                list(df.columns),
            )
            return pd.DataFrame()  # Fail-closed: don't leak unfiltered data

        # Normalize as_of for string comparison (date columns)
        as_of_date = as_of.date() if isinstance(as_of, datetime) else as_of

        # Handle both datetime and date columns with timezone awareness
        col = df[date_col]
        if pd.api.types.is_datetime64_any_dtype(col):
            ts = pd.Timestamp(as_of)
            # Normalize timezone: strip both to naive or localize to UTC
            if col.dt.tz is None and ts.tz is not None:
                ts = ts.tz_localize(None)
            elif col.dt.tz is not None and ts.tz is None:
                ts = ts.tz_localize("UTC")  # all stored columns are UTC
            mask = col <= ts
        else:
            # String dates or date objects
            mask = col.astype(str) <= str(as_of_date)

        filtered = df.loc[mask].sort_values(date_col)
        return filtered

    @staticmethod
    def get_latest_before(
        df: pd.DataFrame,
        as_of: datetime,
        date_col: str = "date",
    ) -> pd.Series | None:
        """Return the most recent row with date <= as_of.

        Returns None if no data available before as_of.
        """
        filtered = DataAccessor.filter_before(df, as_of, date_col)
        if filtered.empty:
            return None
        return filtered.iloc[-1]

    @staticmethod
    def get_latest_value(
        df: pd.DataFrame,
        as_of: datetime,
        value_col: str,
        date_col: str = "date",
    ) -> float | None:
        """Return the most recent value of a column before as_of."""
        row = DataAccessor.get_latest_before(df, as_of, date_col)
        if row is None:
            return None
        val = row.get(value_col)
        if val is None or (isinstance(val, float) and val != val):  # NaN check
            return None
        return float(val)
