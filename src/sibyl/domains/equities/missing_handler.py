"""Principled missing data handling for ML portfolios.

Cross-sectional median fill, feature availability masks,
and missingness-as-feature indicators.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MissingHandlerConfig:
    """Configuration for missing value handling."""

    strategy: str = "cross_sectional_median"  # or "forward_fill", "zero", "drop"
    add_missingness_indicators: bool = True
    max_missing_pct: float = 0.50  # drop features above this
    min_observations: int = 30  # drop tickers below this


@dataclass
class MissingReport:
    """Summary of missing data handling decisions."""

    n_features_original: int
    n_features_kept: int
    n_features_dropped: list[str]
    n_indicators_added: int
    fill_stats: dict[str, dict[str, float]]  # feature -> {pct_missing, fill_value}


class MissingHandler:
    """Handles missing values for cross-sectional ML pipelines.

    Designed for equities panels where features are computed per ticker
    per date, and many may be unavailable for subsets of the universe.
    """

    def __init__(self, config: MissingHandlerConfig | None = None) -> None:
        self._config = config or MissingHandlerConfig()
        self._fill_values: dict[str, float] = {}
        self._kept_features: list[str] = []
        self._indicator_features: list[str] = []
        self._fitted = False

    def fit_transform(
        self,
        df: pd.DataFrame,
        *,
        date_col: str = "date",
        ticker_col: str = "ticker",
    ) -> tuple[pd.DataFrame, MissingReport]:
        """Fit on training data and transform.

        Steps:
          1. Identify feature columns (everything except date_col, ticker_col)
          2. Drop features with missing > max_missing_pct
          3. Drop tickers with fewer than min_observations non-null rows
          4. Fill missing values per strategy
          5. Add missingness indicator columns if configured

        Returns (transformed_df, report).
        """
        df = df.copy()
        meta_cols = [c for c in [date_col, ticker_col] if c in df.columns]
        feature_cols = [c for c in df.columns if c not in meta_cols]

        n_original = len(feature_cols)

        # Step 2: drop sparse features
        df, dropped = self._drop_sparse(df, feature_cols)
        feature_cols = [c for c in feature_cols if c not in dropped]

        # Step 3: drop tickers with too few observations
        if ticker_col in df.columns:
            obs_counts = df.groupby(ticker_col)[feature_cols].apply(
                lambda g: g.notna().any(axis=1).sum()
            )
            keep_tickers = obs_counts[
                obs_counts >= self._config.min_observations
            ].index
            n_before = df[ticker_col].nunique()
            df = df[df[ticker_col].isin(keep_tickers)].copy()
            n_after = df[ticker_col].nunique()
            if n_before > n_after:
                logger.info(
                    "Dropped %d tickers with < %d observations",
                    n_before - n_after,
                    self._config.min_observations,
                )

        # Build fill stats and capture NaN mask before filling
        fill_stats: dict[str, dict[str, float]] = {}
        nan_mask: dict[str, pd.Series] = {}
        for col in feature_cols:
            pct = float(df[col].isna().mean())
            fill_stats[col] = {"pct_missing": pct, "fill_value": np.nan}
            if pct > 0:
                nan_mask[col] = df[col].isna().copy()

        # Step 4: fill missing values
        if self._config.strategy == "cross_sectional_median":
            df = self._cross_sectional_fill(df, date_col, feature_cols)
        elif self._config.strategy == "forward_fill":
            if ticker_col in df.columns:
                df = df.sort_values([ticker_col, date_col])
                df[feature_cols] = df.groupby(ticker_col)[feature_cols].ffill()
            else:
                df = df.sort_values(date_col)
                df[feature_cols] = df[feature_cols].ffill()
            # Store overall median as fallback for remaining NaN
            for col in feature_cols:
                med = float(df[col].median()) if df[col].notna().any() else 0.0
                self._fill_values[col] = med
                fill_stats[col]["fill_value"] = med
            df[feature_cols] = df[feature_cols].fillna(
                {c: self._fill_values[c] for c in feature_cols}
            )
        elif self._config.strategy == "zero":
            for col in feature_cols:
                self._fill_values[col] = 0.0
                fill_stats[col]["fill_value"] = 0.0
            df[feature_cols] = df[feature_cols].fillna(0.0)
        elif self._config.strategy == "drop":
            df = df.dropna(subset=feature_cols).copy()
            for col in feature_cols:
                self._fill_values[col] = np.nan
        else:
            raise ValueError(f"Unknown strategy: {self._config.strategy}")

        # Update fill_stats with learned fill values for cross-sectional
        if self._config.strategy == "cross_sectional_median":
            for col in feature_cols:
                fill_stats[col]["fill_value"] = self._fill_values.get(col, np.nan)

        # Step 5: add missingness indicators using captured NaN mask
        n_indicators = 0
        self._indicator_features = []
        if self._config.add_missingness_indicators:
            for col in feature_cols:
                if col in nan_mask:
                    ind_col = f"{col}_missing"
                    df[ind_col] = nan_mask[col].astype(int)
                    # Re-index to match df after possible row drops
                    df[ind_col] = (
                        df[ind_col].reindex(df.index).fillna(0).astype(int)
                    )
                    self._indicator_features.append(ind_col)
                    n_indicators += 1

        self._kept_features = list(feature_cols)
        self._fitted = True

        report = MissingReport(
            n_features_original=n_original,
            n_features_kept=len(feature_cols),
            n_features_dropped=dropped,
            n_indicators_added=n_indicators,
            fill_stats=fill_stats,
        )
        logger.info(
            "MissingHandler: %d -> %d features, %d indicators, strategy=%s",
            n_original,
            len(feature_cols),
            n_indicators,
            self._config.strategy,
        )
        return df, report

    def transform(
        self,
        df: pd.DataFrame,
        *,
        date_col: str = "date",
        ticker_col: str = "ticker",
    ) -> pd.DataFrame:
        """Transform new data using learned fill values and feature set.

        Must call fit_transform first.
        """
        if not self._fitted:
            raise RuntimeError("Must call fit_transform before transform")

        df = df.copy()
        meta_cols = [c for c in [date_col, ticker_col] if c in df.columns]

        # Keep only features that survived fit_transform
        missing_feats = [c for c in self._kept_features if c not in df.columns]
        if missing_feats:
            logger.warning(
                "Transform: %d learned features not in new data, adding as NaN",
                len(missing_feats),
            )
            for col in missing_feats:
                df[col] = np.nan

        # Add missingness indicators BEFORE filling
        for ind_col in self._indicator_features:
            base_col = ind_col.removesuffix("_missing")
            if base_col in df.columns:
                df[ind_col] = df[base_col].isna().astype(int)
            else:
                df[ind_col] = 1  # entirely missing feature → all marked missing

        # Fill using learned values
        feature_cols = self._kept_features
        if self._config.strategy == "cross_sectional_median":
            # Per-date median from new data, fallback to learned overall median
            if date_col in df.columns:
                date_medians = df.groupby(date_col)[feature_cols].transform("median")
                for col in feature_cols:
                    mask = df[col].isna()
                    if mask.any():
                        df.loc[mask, col] = date_medians.loc[mask, col]
            # Fallback: learned overall median
            remaining_fills = {
                c: self._fill_values[c]
                for c in feature_cols
                if c in self._fill_values
            }
            df[feature_cols] = df[feature_cols].fillna(remaining_fills)
        elif self._config.strategy == "forward_fill":
            if ticker_col in df.columns:
                df = df.sort_values([ticker_col, date_col])
                df[feature_cols] = df.groupby(ticker_col)[feature_cols].ffill()
            else:
                df = df.sort_values(date_col)
                df[feature_cols] = df[feature_cols].ffill()
            remaining_fills = {
                c: self._fill_values[c]
                for c in feature_cols
                if c in self._fill_values
            }
            df[feature_cols] = df[feature_cols].fillna(remaining_fills)
        elif self._config.strategy == "zero":
            df[feature_cols] = df[feature_cols].fillna(0.0)
        elif self._config.strategy == "drop":
            df = df.dropna(subset=feature_cols).copy()

        # Keep only expected columns
        keep = meta_cols + feature_cols + self._indicator_features
        extra = [c for c in df.columns if c not in keep]
        if extra:
            df = df.drop(columns=extra)

        return df

    def _cross_sectional_fill(
        self,
        df: pd.DataFrame,
        date_col: str,
        feature_cols: list[str],
    ) -> pd.DataFrame:
        """Per-date median fill.

        For each date, fill NaN with the cross-sectional median of that
        feature on that date. Store overall median as fallback for dates
        where all values are NaN.
        """
        # Compute and store overall medians as fallback
        for col in feature_cols:
            if df[col].notna().any():
                self._fill_values[col] = float(df[col].median())
            else:
                self._fill_values[col] = 0.0

        if date_col in df.columns:
            date_medians = df.groupby(date_col)[feature_cols].transform("median")
            for col in feature_cols:
                mask = df[col].isna()
                if mask.any():
                    df.loc[mask, col] = date_medians.loc[mask, col]

        # Fallback: overall median for any remaining NaN
        df[feature_cols] = df[feature_cols].fillna(
            {c: self._fill_values[c] for c in feature_cols}
        )
        return df

    def _add_indicators(
        self,
        df: pd.DataFrame,
        feature_cols: list[str],
    ) -> pd.DataFrame:
        """Add binary indicator columns.

        ``{feature}_missing`` = 1 where original was NaN, 0 otherwise.
        """
        for col in feature_cols:
            ind_col = f"{col}_missing"
            df[ind_col] = df[col].isna().astype(int)
            if ind_col not in self._indicator_features:
                self._indicator_features.append(ind_col)
        return df

    def _drop_sparse(
        self,
        df: pd.DataFrame,
        feature_cols: list[str],
    ) -> tuple[pd.DataFrame, list[str]]:
        """Drop features exceeding max_missing_pct.

        Returns (df_with_sparse_dropped, list_of_dropped_feature_names).
        """
        dropped: list[str] = []
        for col in feature_cols:
            pct_missing = df[col].isna().mean()
            if pct_missing > self._config.max_missing_pct:
                dropped.append(col)
                logger.debug(
                    "Dropping feature %s: %.1f%% missing > %.1f%% threshold",
                    col,
                    pct_missing * 100,
                    self._config.max_missing_pct * 100,
                )
        if dropped:
            df = df.drop(columns=dropped)
        return df, dropped
