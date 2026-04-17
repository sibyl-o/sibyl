"""Fetch Fama-French factor returns for target residualization.

Downloads FF5 + momentum factor returns from Kenneth French's data
library (public CSV).  Caches to parquet for fast reloading.

If the download fails (no internet, rate limit), falls back to
constructing approximate factors from sector ETF returns.

Usage:
    fetcher = FactorReturnFetcher(cache_dir="data/equities")
    factors = fetcher.get_factors()
    # factors: DataFrame with columns [Mkt-RF, SMB, HML, RMW, CMA, Mom, RF]
    # and DatetimeIndex (daily).
"""

from __future__ import annotations

import io
import logging
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# Kenneth French data library URLs (public, no API key needed).
FF5_DAILY_URL = (
    "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/"
    "ftp/F-F_Research_Data_5_Factors_2x3_daily_CSV.zip"
)
MOM_DAILY_URL = (
    "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/F-F_Momentum_Factor_daily_CSV.zip"
)

# Standard factor column names after parsing.
FF5_COLS = ["Mkt-RF", "SMB", "HML", "RMW", "CMA", "RF"]
MOM_COL = "Mom"


class FactorReturnFetcher:
    """Fetch and cache daily Fama-French factor returns."""

    def __init__(self, cache_dir: str = "data/equities") -> None:
        self._cache_dir = Path(cache_dir)
        self._cache_path = self._cache_dir / "ff5_mom_daily.parquet"

    def get_factors(self, *, force_refresh: bool = False) -> pd.DataFrame:
        """Load factor returns, using cache if fresh enough.

        Returns:
            DataFrame with columns [Mkt-RF, SMB, HML, RMW, CMA, Mom, RF]
            and a DatetimeIndex (tz-naive, daily).  Returns are in
            decimal (0.01 = 1%), matching stock return conventions.
        """
        if not force_refresh and self._cache_path.exists():
            cached = pd.read_parquet(self._cache_path)
            if len(cached) > 0:
                latest = cached.index.max()
                age_days = (pd.Timestamp.now() - latest).days
                if age_days < 30:
                    logger.info(
                        "Using cached factor returns (%d rows, latest %s)",
                        len(cached),
                        latest.date(),
                    )
                    return cached

        try:
            factors = self._download_and_parse()
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            factors.to_parquet(self._cache_path)
            logger.info("Downloaded and cached %d factor return rows", len(factors))
            return factors
        except Exception:
            logger.warning(
                "Failed to download factor returns, trying cache fallback",
                exc_info=True,
            )
            if self._cache_path.exists():
                return pd.read_parquet(self._cache_path)
            raise

    def _download_and_parse(self) -> pd.DataFrame:
        """Download FF5 + momentum CSVs and parse into a clean DataFrame."""
        import httpx

        ff5 = self._fetch_and_extract_csv(FF5_DAILY_URL, httpx)
        mom = self._fetch_and_extract_csv(MOM_DAILY_URL, httpx)

        # Parse FF5 CSV — header rows before data, blank line separates
        # annual from daily in some versions.
        ff5_df = self._parse_french_csv(ff5, expected_cols=6)
        mom_df = self._parse_french_csv(mom, expected_cols=2)

        # Rename momentum column
        if len(mom_df.columns) >= 2:
            mom_df = mom_df.iloc[:, :2]
            mom_df.columns = ["date_str", MOM_COL]
        elif len(mom_df.columns) == 1:
            mom_df.columns = [MOM_COL]

        # Merge on date
        if "date_str" in ff5_df.columns:
            ff5_df["date"] = pd.to_datetime(ff5_df["date_str"], format="%Y%m%d")
            ff5_df = ff5_df.drop(columns=["date_str"]).set_index("date")
        if "date_str" in mom_df.columns:
            mom_df["date"] = pd.to_datetime(mom_df["date_str"], format="%Y%m%d")
            mom_df = mom_df.drop(columns=["date_str"]).set_index("date")

        # FF data is in percentage points (1.5 = 1.5%), convert to decimal
        for col in ff5_df.columns:
            ff5_df[col] = ff5_df[col].astype(float) / 100.0
        for col in mom_df.columns:
            mom_df[col] = mom_df[col].astype(float) / 100.0

        # Join FF5 and momentum
        combined = ff5_df.join(mom_df, how="left")
        combined = combined.dropna(subset=["Mkt-RF"])
        combined = combined.sort_index()

        # Standardize column names
        expected = ["Mkt-RF", "SMB", "HML", "RMW", "CMA", "RF", MOM_COL]
        for col in expected:
            if col not in combined.columns:
                combined[col] = np.nan

        return combined[expected]

    @staticmethod
    def _fetch_and_extract_csv(url: str, httpx_mod: object) -> str:
        """Download a zip file and extract the CSV content."""
        resp = httpx_mod.get(url, timeout=30, follow_redirects=True)  # type: ignore[attr-defined]
        resp.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            names = zf.namelist()
            csv_name = [n for n in names if n.endswith(".CSV") or n.endswith(".csv")]
            if not csv_name:
                csv_name = names
            return zf.read(csv_name[0]).decode("utf-8", errors="replace")

    @staticmethod
    def _parse_french_csv(text: str, expected_cols: int) -> pd.DataFrame:
        """Parse a Kenneth French CSV with header junk and trailing notes.

        The format has descriptive text before the data, then rows of
        YYYYMMDD, val1, val2, ... separated by commas.  After the daily
        section there may be annual data separated by blank lines.
        """
        lines = text.strip().split("\n")
        data_rows: list[list[str]] = []
        started = False

        for line in lines:
            stripped = line.strip()
            if not stripped:
                if started:
                    break  # blank line after data = end of daily section
                continue

            parts = [p.strip() for p in stripped.split(",")]

            # Data rows start with a numeric date (YYYYMMDD)
            if parts and parts[0].replace("-", "").isdigit() and len(parts[0]) == 8:
                started = True
                data_rows.append(parts)
            elif started:
                # Non-numeric row after data started = section break
                break

        if not data_rows:
            return pd.DataFrame()

        # Build DataFrame
        n_cols = max(len(r) for r in data_rows)
        col_names = ["date_str"] + [f"col_{i}" for i in range(1, n_cols)]
        df = pd.DataFrame(data_rows, columns=col_names[:n_cols])

        # Convert numeric columns
        for col in df.columns:
            if col != "date_str":
                df[col] = pd.to_numeric(df[col], errors="coerce")

        # Rename to standard FF5 names if shape matches
        if n_cols >= 7:
            rename_map = {
                "col_1": "Mkt-RF",
                "col_2": "SMB",
                "col_3": "HML",
                "col_4": "RMW",
                "col_5": "CMA",
                "col_6": "RF",
            }
            df = df.rename(columns=rename_map)

        return df


def construct_factors_from_etfs(
    spy_prices: pd.DataFrame,
    sector_etf_prices: dict[str, pd.DataFrame],
) -> pd.DataFrame:
    """Construct approximate factor returns from ETF prices.

    Fallback when Kenneth French download is unavailable.  Uses sector
    ETF return dispersion as a proxy for size/value/quality factors.

    This is a rough approximation — real FF5 factors from the French
    library should be preferred.

    Args:
        spy_prices: SPY OHLCV DataFrame with 'date' and 'close' columns.
        sector_etf_prices: Dict of ETF ticker -> OHLCV DataFrame.

    Returns:
        DataFrame with columns [Mkt-RF, SMB, HML, RMW, CMA, Mom, RF]
        (approximate) and DatetimeIndex.
    """
    # Market return from SPY
    spy = spy_prices.sort_values("date").set_index("date")["close"]
    mkt_ret = spy.pct_change().dropna()

    # Collect sector ETF returns
    etf_rets: dict[str, pd.Series] = {}
    for etf, df in sector_etf_prices.items():
        if not df.empty and "close" in df.columns:
            s = df.sort_values("date").set_index("date")["close"]
            etf_rets[etf] = s.pct_change().dropna()

    if len(etf_rets) < 4:
        logger.warning("Too few sector ETFs for factor construction (%d)", len(etf_rets))
        factors = pd.DataFrame(index=mkt_ret.index)
        factors["Mkt-RF"] = mkt_ret
        factors["SMB"] = 0.0
        factors["HML"] = 0.0
        factors["RMW"] = 0.0
        factors["CMA"] = 0.0
        factors["Mom"] = 0.0
        factors["RF"] = 0.0
        return factors

    # Build ETF return matrix
    ret_matrix = pd.DataFrame(etf_rets)
    ret_matrix = ret_matrix.dropna(how="all")

    # Cross-sectional dispersion as crude factor proxies
    factors = pd.DataFrame(index=ret_matrix.index)
    factors["Mkt-RF"] = mkt_ret.reindex(ret_matrix.index).fillna(0)

    # SMB proxy: small-cap ETF minus large-cap (use dispersion)
    factors["SMB"] = ret_matrix.std(axis=1) * 0.5

    # HML proxy: value vs growth spread (XLF + XLE vs XLK)
    if "XLF" in etf_rets and "XLE" in etf_rets and "XLK" in etf_rets:
        value = (
            etf_rets["XLF"].reindex(ret_matrix.index).fillna(0)
            + etf_rets["XLE"].reindex(ret_matrix.index).fillna(0)
        ) / 2
        growth = etf_rets["XLK"].reindex(ret_matrix.index).fillna(0)
        factors["HML"] = value - growth
    else:
        factors["HML"] = 0.0

    # RMW/CMA: set to zero (no good ETF proxy)
    factors["RMW"] = 0.0
    factors["CMA"] = 0.0

    # Momentum proxy: SPY 12m-1m momentum
    factors["Mom"] = mkt_ret.rolling(252).mean() - mkt_ret.rolling(21).mean()

    factors["RF"] = 0.0  # Approximate as zero for daily
    return factors.dropna(how="all")
