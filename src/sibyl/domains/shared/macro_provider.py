"""Shared macro data provider for FRED parquet access.

Unifies FRED series reading between economics and equities domains.
Both domains previously had duplicate helper functions for reading
FRED parquets — this module provides a single shared implementation
with TTL-cached parquet loading (4 hours).

Usage:
    provider = MacroDataProvider(data_dir="data/crypto")
    macro = provider.load()
    vix = provider.latest_value(macro, "VIXCLS", as_of)
    arr = provider.series_array(macro, "VIXCLS", as_of, lookback=252)
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# Default directory containing FRED parquets (shared from crypto ingestion).
FRED_DATA_DIR = "data/crypto"

# Union of FRED series consumed by economics (17) and equities (6).
# Equities' DGS10, DGS2, VIXCLS, DTWEXBGS overlap with economics.
# DBAA and DAAA are equities-only (corporate bond yields for credit spread).
ALL_FRED_SERIES: list[str] = [
    # Economics domain (17)
    "DFF",
    "DGS10",
    "DGS2",
    "VIXCLS",
    "DTWEXBGS",
    "ICSA",
    "CCSA",
    "MANEMP",
    "IPMAN",
    "T10YIE",
    "T5YIFR",
    "BAMLH0A0HYM2",
    "UNRATE",
    "CPIAUCSL",
    "GDPC1",
    "PAYEMS",
    "PCE",
    # Equities-only (2)
    "DBAA",
    "DAAA",
    # Housing + energy stress (KOL-thesis)
    "MORTGAGE30US",
    "HOUST",
    "PERMIT",
    "MSACSR",
    "DCOILWTICO",
]

# Default TTL: 4 hours (14400 seconds).
_DEFAULT_TTL = 14400


class MacroDataProvider:
    """TTL-cached FRED parquet reader for cross-domain macro features.

    Parameters
    ----------
    data_dir:
        Directory containing macro parquet files (``macro_{SERIES}.parquet``).
        Defaults to ``data/crypto`` where FRED parquets are stored.
    ttl_seconds:
        Cache TTL in seconds.  Parquets are re-read after this interval.
    series_ids:
        Optional explicit series inventory. Defaults to ALL_FRED_SERIES.
    """

    def __init__(
        self,
        data_dir: str | Path = "data/crypto",
        ttl_seconds: int = _DEFAULT_TTL,
        *,
        series_ids: Sequence[str] | None = None,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._ttl = ttl_seconds
        self._series_ids = tuple(
            dict.fromkeys(ALL_FRED_SERIES if series_ids is None else series_ids)
        )
        self._cache: dict[str, pd.DataFrame] | None = None
        self._cache_time: float = 0.0
        self._lock = threading.Lock()

    def load(self) -> dict[str, pd.DataFrame]:
        """Load all FRED parquets, returning dict[series_id -> DataFrame].

        Uses monotonic-clock TTL caching with double-checked locking
        for thread safety.
        """
        now = time.monotonic()
        if self._cache is not None and (now - self._cache_time) < self._ttl:
            return self._cache

        with self._lock:
            # Re-check after acquiring lock (another thread may have loaded)
            now = time.monotonic()
            if self._cache is not None and (now - self._cache_time) < self._ttl:
                return self._cache
            return self._load_uncached()

    def _load_uncached(self) -> dict[str, pd.DataFrame]:
        """Load all FRED parquets (called under lock).

        Supports two filesystem layouts:
            <data_dir>/macro_<SERIES>.parquet   — flat with macro_ prefix
                                                 (crypto convention)
            <data_dir>/macro/<SERIES>.parquet   — macro/ subdir, no prefix
                                                 (equities convention)
        First match wins; if neither exists, the series is skipped.
        """
        macro: dict[str, pd.DataFrame] = {}
        for series_id in self._series_ids:
            candidates = [
                self._data_dir / f"macro_{series_id}.parquet",
                self._data_dir / "macro" / f"{series_id}.parquet",
            ]
            path = next((p for p in candidates if p.exists()), None)
            if path is None:
                continue
            try:
                df = pd.read_parquet(path)
                if df.empty:
                    continue
                # Normalise column names
                df.columns = [c.lower() for c in df.columns]
                if "timestamp" not in df.columns and "date" in df.columns:
                    df = df.rename(columns={"date": "timestamp"})
                df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
                if "value" not in df.columns:
                    # Explicitly find the value column — don't guess by position
                    non_ts = [c for c in df.columns if c != "timestamp"]
                    if len(non_ts) == 1:
                        df = df.rename(columns={non_ts[0]: "value"})
                    else:
                        logger.warning(
                            "FRED parquet %s has %d non-timestamp columns %s "
                            "and no 'value' column — skipping",
                            path,
                            len(non_ts),
                            non_ts,
                        )
                        continue
                df["value"] = pd.to_numeric(df["value"], errors="coerce")
                df = df.dropna(subset=["value"])
                df = df.sort_values("timestamp").reset_index(drop=True)
                macro[series_id] = df
            except Exception:
                logger.debug("Failed to load FRED parquet %s", path, exc_info=True)

        self._cache = macro
        self._cache_time = time.monotonic()
        logger.debug(
            "MacroDataProvider loaded %d/%d FRED series", len(macro), len(self._series_ids)
        )
        return macro

    def invalidate(self) -> None:
        """Force cache invalidation."""
        self._cache = None
        self._cache_time = 0.0

    # -- Query helpers (stateless, take macro dict) ----------------------

    @staticmethod
    def _series_and_stamp(
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: object,
    ) -> tuple[pd.DataFrame, pd.Timestamp] | None:
        """The series frame and *as_of* coerced onto the frame's tz convention.

        The one place the tz-branching lives — three lookups share it, so they
        cannot drift (review: ``latest_observation`` began life as a verbatim copy
        of ``latest_value``'s branches).
        """
        if macro is None or as_of is None:
            return None
        df = macro.get(series_id)
        if df is None or df.empty:
            return None
        ts = pd.Timestamp(as_of)
        if hasattr(df["timestamp"].dt, "tz") and df["timestamp"].dt.tz is not None:
            if ts.tzinfo is None:
                ts = ts.tz_localize(df["timestamp"].dt.tz)
        elif ts.tzinfo is not None:
            ts = ts.tz_localize(None)
        return df, ts

    @staticmethod
    def latest_observation(
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: object,
    ) -> tuple[pd.Timestamp, float] | None:
        """``(observation_date, value)`` at or before *as_of*, or ``None``.

        The same lookup as :meth:`latest_value`, except it also returns WHEN the
        value was observed — which the caller usually needs and cannot recover.

        ``latest_value`` answers "the newest value not after this date", and a
        caller reading it as "the value on this date" is silently wrong whenever
        the series lags. FRED's daily rate series publish a few business days
        behind, so asking for a date inside that lag returns a row from before it
        with no signal that it did.

        The concrete cost of not having this: the KXFEDDECISION settler compared
        ``latest_value(DFF, meeting - 1d)`` against
        ``latest_value(DFF, meeting + 2d)``. Measured against the live store, whose
        publication lag is 5 days, every 2026 meeting resolved BOTH calls to the
        same pre-decision row, so every contract settled "the Fed held" with a
        delta of zero regardless of what the Fed actually did. A caller that can
        see the observation date can refuse instead.

        The timestamp is the row's OBSERVATION date as the ingest stamped it
        (FRED ``obs.date`` at midnight UTC — see ``macro_fetcher``), never the
        date the row reached the store. A late-published row keeps its own date.
        """
        found = MacroDataProvider._series_and_stamp(macro, series_id, as_of)
        if found is None:
            return None
        df, ts = found
        filtered = df[df["timestamp"] <= ts]
        if filtered.empty:
            return None
        return pd.Timestamp(filtered["timestamp"].iloc[-1]), float(filtered["value"].iloc[-1])

    @staticmethod
    def first_observation_on_or_after(
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: object,
    ) -> tuple[pd.Timestamp, float] | None:
        """``(observation_date, value)`` of the FIRST row dated at or after *as_of*,
        or ``None`` while no such row exists.

        The complement of :meth:`latest_observation`, for a caller that needs the
        value ON an event date and is prepared to WAIT for it. Reading "the newest
        row not after today" instead admits whatever the store holds once any row
        clears the date — after a pause that can be a later event's print
        (settling a July FOMC from September's rate) or an intermeeting move.
        The first row on/after the event is the event's own print; ``None`` means
        it has not been published yet, which the caller reports as pending rather
        than answering from the wrong row.
        """
        found = MacroDataProvider._series_and_stamp(macro, series_id, as_of)
        if found is None:
            return None
        df, ts = found
        filtered = df[df["timestamp"] >= ts]
        if filtered.empty:
            return None
        return pd.Timestamp(filtered["timestamp"].iloc[0]), float(filtered["value"].iloc[0])

    @staticmethod
    def latest_value(
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: object,
    ) -> float | None:
        """Get the latest value for a FRED series at or before *as_of*.

        Parameters
        ----------
        macro:
            Dict from ``load()``.
        series_id:
            FRED series identifier (e.g. "VIXCLS").
        as_of:
            Point in time (datetime or Timestamp).
        """
        obs = MacroDataProvider.latest_observation(macro, series_id, as_of)
        return None if obs is None else obs[1]

    @staticmethod
    def change_value(
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: object,
        lookback: int,
    ) -> float | None:
        """Get the change in a FRED series over *lookback* observations."""
        if macro is None or as_of is None:
            return None
        df = macro.get(series_id)
        if df is None or df.empty:
            return None
        ts = pd.Timestamp(as_of)
        if hasattr(df["timestamp"].dt, "tz") and df["timestamp"].dt.tz is not None:
            if ts.tzinfo is None:
                ts = ts.tz_localize(df["timestamp"].dt.tz)
        elif ts.tzinfo is not None:
            ts = ts.tz_localize(None)
        filtered = df[df["timestamp"] <= ts]
        if len(filtered) < lookback + 1:
            return None
        return float(filtered["value"].iloc[-1]) - float(filtered["value"].iloc[-lookback - 1])

    @staticmethod
    def rolling_mean(
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: object,
        window: int,
    ) -> float | None:
        """Compute rolling mean over the last *window* observations."""
        if macro is None or as_of is None:
            return None
        df = macro.get(series_id)
        if df is None or df.empty:
            return None
        ts = pd.Timestamp(as_of)
        if hasattr(df["timestamp"].dt, "tz") and df["timestamp"].dt.tz is not None:
            if ts.tzinfo is None:
                ts = ts.tz_localize(df["timestamp"].dt.tz)
        elif ts.tzinfo is not None:
            ts = ts.tz_localize(None)
        filtered = df[df["timestamp"] <= ts]
        if len(filtered) < window:
            return None
        return float(filtered["value"].iloc[-window:].mean())

    @staticmethod
    def series_array(
        macro: dict[str, pd.DataFrame] | None,
        series_id: str,
        as_of: object,
        lookback: int,
    ) -> np.ndarray | None:
        """Get the last *lookback* values for a FRED series up to *as_of*."""
        if macro is None or as_of is None:
            return None
        df = macro.get(series_id)
        if df is None or df.empty:
            return None
        ts = pd.Timestamp(as_of)
        if hasattr(df["timestamp"].dt, "tz") and df["timestamp"].dt.tz is not None:
            if ts.tzinfo is None:
                ts = ts.tz_localize(df["timestamp"].dt.tz)
        elif ts.tzinfo is not None:
            ts = ts.tz_localize(None)
        filtered = df[df["timestamp"] <= ts]
        if filtered.empty:
            return None
        vals: np.ndarray = filtered["value"].values.astype(float)
        return vals[-lookback:] if len(vals) >= lookback else vals
