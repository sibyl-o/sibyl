"""Vol surface arbitrage scanner for equities options.

Reads OCaml sibyl-dx vol arb output (SVI z-scores) via IPC and
identifies mispriced options across the liquid equities universe.

Complements the existing EquitiesMarketScanner by adding an options
overlay: stocks where the vol surface shows significant mispricing
get additional signals.

Usage:
    scanner = VolArbScanner()
    opportunities = scanner.scan()
    for opp in opportunities:
        print(f"{opp['ticker']}: {opp['signal']}")
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.constants import IPC_BASE_DIR

logger = logging.getLogger(__name__)


class VolArbScanner:
    """Scan for vol surface arbitrage across equities options.

    Reads IV feature cache (from OptionsIVFetcher) and optional OCaml
    IPC data (from sibyl-dx vol_arb strategy) to identify:
    1. Stocks with unusually high VRP (IV >> realized vol)
    2. Skew dislocations (extreme put-call skew)
    3. Term structure anomalies (inverted or very steep)
    """

    def __init__(
        self,
        iv_cache_dir: str = "data/equities/options_iv",
        ipc_dir: str = IPC_BASE_DIR,
    ) -> None:
        self._iv_cache_dir = Path(iv_cache_dir)
        self._ipc_dir = Path(ipc_dir)

    def scan(
        self,
        tickers: list[str] | None = None,
        *,
        min_vrp: float = 0.05,
        min_skew_zscore: float = 2.0,
    ) -> list[dict[str, Any]]:
        """Scan universe for vol surface opportunities.

        Args:
            tickers: Optional ticker list.  If None, scans all cached.
            min_vrp: Minimum IV-realized spread to flag (annualized).
            min_skew_zscore: Minimum skew z-score to flag.

        Returns:
            List of opportunity dicts sorted by signal strength.
        """
        if tickers is None:
            tickers = self._discover_cached_tickers()

        if not tickers:
            return []

        # Load all cached IV data
        all_data: dict[str, pd.DataFrame] = {}
        for ticker in tickers:
            df = self._load_ticker(ticker)
            if not df.empty:
                all_data[ticker] = df

        if not all_data:
            return []

        # Compute cross-sectional statistics for z-scoring
        latest_features = self._get_latest_features(all_data)
        if latest_features.empty:
            return []

        opportunities: list[dict[str, Any]] = []

        # 1. VRP opportunities (high IV - realized spread)
        vrp_col = "iv_realized_spread"
        if vrp_col in latest_features.columns:
            vrp = latest_features[vrp_col].dropna()
            if len(vrp) >= 5:
                vrp_mean = vrp.mean()
                vrp_std = vrp.std()
                for ticker, row in latest_features.iterrows():
                    spread = row.get(vrp_col)
                    if spread is not None and not np.isnan(spread):
                        if spread > min_vrp:
                            zscore = (spread - vrp_mean) / vrp_std if vrp_std > 0 else 0.0
                            opportunities.append(
                                {
                                    "ticker": ticker,
                                    "signal": "high_vrp",
                                    "value": round(float(spread), 4),
                                    "zscore": round(float(zscore), 2),
                                    "description": f"VRP {spread:.1%} (sell vol)",
                                }
                            )

        # 2. Skew dislocations
        skew_col = "iv_skew_25d"
        if skew_col in latest_features.columns:
            skew = latest_features[skew_col].dropna()
            if len(skew) >= 5:
                skew_mean = skew.mean()
                skew_std = skew.std()
                for ticker, row in latest_features.iterrows():
                    s = row.get(skew_col)
                    if s is not None and not np.isnan(s) and skew_std > 0:
                        zscore = (s - skew_mean) / skew_std
                        if abs(zscore) > min_skew_zscore:
                            direction = "put skew rich" if zscore > 0 else "call skew rich"
                            opportunities.append(
                                {
                                    "ticker": ticker,
                                    "signal": "skew_dislocation",
                                    "value": round(float(s), 4),
                                    "zscore": round(float(zscore), 2),
                                    "description": f"{direction} (z={zscore:.1f})",
                                }
                            )

        # 3. Term structure anomalies (inverted)
        term_col = "iv_term_slope"
        if term_col in latest_features.columns:
            term = latest_features[term_col].dropna()
            if len(term) >= 5:
                for ticker, row in latest_features.iterrows():
                    t = row.get(term_col)
                    if t is not None and not np.isnan(t) and t < -0.1:
                        opportunities.append(
                            {
                                "ticker": ticker,
                                "signal": "inverted_term",
                                "value": round(float(t), 4),
                                "zscore": 0.0,
                                "description": f"Inverted term structure ({t:.1%})",
                            }
                        )

        # 4. OCaml DX vol arb output (if available)
        dx_opps = self._read_dx_vol_arb()
        opportunities.extend(dx_opps)

        # Sort by absolute z-score
        opportunities.sort(key=lambda x: abs(x.get("zscore", 0)), reverse=True)
        return opportunities

    def _discover_cached_tickers(self) -> list[str]:
        """Find all tickers with cached IV data."""
        if not self._iv_cache_dir.exists():
            return []
        return [
            p.stem.upper()
            for p in self._iv_cache_dir.glob("*.parquet")
            if p.stem.upper() != "SUMMARY"
        ]

    def _load_ticker(self, ticker: str) -> pd.DataFrame:
        path = self._iv_cache_dir / f"{ticker.upper()}.parquet"
        if path.exists():
            try:
                return pd.read_parquet(path)
            except Exception:
                return pd.DataFrame()
        return pd.DataFrame()

    def _get_latest_features(self, all_data: dict[str, pd.DataFrame]) -> pd.DataFrame:
        """Extract latest row from each ticker into a cross-sectional frame."""
        rows = {}
        for ticker, df in all_data.items():
            if "date" in df.columns:
                df = df.sort_values("date")
            if not df.empty:
                rows[ticker] = df.iloc[-1].to_dict()
        if not rows:
            return pd.DataFrame()
        return pd.DataFrame.from_dict(rows, orient="index")

    def _read_dx_vol_arb(self) -> list[dict[str, Any]]:
        """Read OCaml DX vol arb IPC output if available."""
        try:
            from sibyl.ipc.bridge import DXBridge

            bridge = DXBridge(str(self._ipc_dir))
            vol_arb = bridge.read_vol_arb()
            if vol_arb is None:
                return []

            opportunities = []
            if abs(vol_arb.mean_zscore) > 1.5:
                opportunities.append(
                    {
                        "ticker": "DX_AGGREGATE",
                        "signal": "dx_vol_arb",
                        "value": round(vol_arb.mean_zscore, 4),
                        "zscore": round(vol_arb.net_skew, 2),
                        "description": (
                            f"OCaml SVI: mean|z|={vol_arb.mean_zscore:.2f}, "
                            f"skew={vol_arb.net_skew:.2f}, "
                            f"{vol_arb.n_expiries} expiries"
                        ),
                    }
                )
            return opportunities
        except Exception:
            return []
