"""Supply chain and revenue concentration analysis.

Estimates revenue concentration, geographic diversity, and supplier
dependency from available fundamental data. Many features will be NaN
until detailed segment data (10-K customer disclosures) is available.

Usage:
    analyzer = SupplyChainAnalyzer()
    signals = analyzer.analyze("AAPL", peers_df, fundamentals)
"""

from __future__ import annotations

import numpy as np
import pandas as pd


class SupplyChainAnalyzer:
    """Analyze supply chain characteristics from available data."""

    @staticmethod
    def analyze(
        ticker: str,
        peers_df: pd.DataFrame | None = None,
        fundamentals: dict | None = None,
    ) -> dict[str, float]:
        """Compute supply chain features.

        Args:
            ticker: Stock ticker.
            peers_df: Peer companies DataFrame with 'peer' column.
            fundamentals: Latest fundamentals dict.

        Returns:
            Dict with supply chain feature values.
        """
        nan = float("nan")
        out = {
            "customer_hhi": nan,
            "geographic_diversity": nan,
            "supplier_dependency_score": nan,
        }

        # Customer HHI: proxy from sector concentration
        # Without actual customer disclosure data, use peer count as diversity proxy
        if peers_df is not None and not peers_df.empty:
            n_peers = len(peers_df)
            # More peers = more competitive market = less concentration power
            # Invert: fewer peers → higher HHI (more concentrated)
            out["customer_hhi"] = 1.0 / max(n_peers, 1)

        # Geographic diversity: proxy from company size
        # Larger companies tend to be more geographically diversified
        if fundamentals:
            market_cap = fundamentals.get("market_cap")
            if market_cap is not None:
                try:
                    mc = float(market_cap)
                    # Log scale: $1B=0.3, $10B=0.5, $100B=0.7, $1T=0.9
                    if mc > 0:
                        out["geographic_diversity"] = min(
                            1.0, np.log10(mc / 1e9) / 3.0 + 0.3
                        )
                except (ValueError, TypeError):
                    pass

        # Supplier dependency: sector-level proxy
        # Capital-intensive sectors (energy, materials) have higher supplier dependency
        # This is a placeholder — real analysis needs 10-K text mining
        if fundamentals:
            capex_ratio = fundamentals.get("capex_to_depreciation")
            if capex_ratio is not None:
                try:
                    out["supplier_dependency_score"] = min(float(capex_ratio), 3.0) / 3.0
                except (ValueError, TypeError):
                    pass

        return out
