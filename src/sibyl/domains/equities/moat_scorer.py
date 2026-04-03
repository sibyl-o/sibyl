"""Competitive moat quantification for equities.

Estimates economic moat strength from fundamental time-series data,
following Morningstar's moat methodology and Greenwald's value investing
framework.

Usage:
    scorer = MoatScorer()
    signals = scorer.score(fundamentals_history)
"""

from __future__ import annotations

import numpy as np


class MoatScorer:
    """Score competitive moat strength from fundamental history."""

    @staticmethod
    def score(fundamentals_history: list[dict] | None) -> dict[str, float]:
        """Compute moat features from quarterly/annual fundamentals.

        Args:
            fundamentals_history: List of fundamental dicts sorted by date.

        Returns:
            Dict with moat feature values.
        """
        nan = float("nan")
        out = {
            "gross_margin_stability": nan,
            "market_share_proxy": nan,
            "switching_cost_proxy": nan,
            "intangible_asset_ratio": nan,
        }

        if not fundamentals_history or len(fundamentals_history) < 4:
            return out

        def _series(key: str) -> list[float]:
            vals = []
            for row in fundamentals_history:
                v = row.get(key)
                if v is not None:
                    try:
                        f = float(v)
                        if not np.isnan(f):
                            vals.append(f)
                    except (ValueError, TypeError):
                        pass
            return vals

        # Gross margin stability: 1 - CV (higher = more stable moat)
        gm_vals = _series("gross_margin")
        if len(gm_vals) >= 4:
            mean_gm = float(np.mean(gm_vals))
            std_gm = float(np.std(gm_vals, ddof=1))
            if mean_gm > 0:
                cv = std_gm / mean_gm
                out["gross_margin_stability"] = max(0.0, 1.0 - cv)

        # Market share proxy: revenue_per_share growth trend
        rps_vals = _series("revenue_per_share")
        if len(rps_vals) >= 4:
            x = np.arange(len(rps_vals), dtype=float)
            y = np.array(rps_vals)
            mean_y = float(np.mean(y))
            if mean_y > 0:
                slope = float(np.polyfit(x, y, 1)[0])
                out["market_share_proxy"] = slope / mean_y

        # Switching cost proxy: revenue stability (low vol = sticky customers)
        rev_vals = _series("revenue_growth_yoy")
        if len(rev_vals) >= 4:
            rev_std = float(np.std(rev_vals, ddof=1))
            out["switching_cost_proxy"] = max(0.0, 1.0 - min(rev_std, 1.0))

        # Intangible asset ratio: (market_cap - book_value) / market_cap
        # Proxy from PB ratio: 1 - (1/PB)
        latest = fundamentals_history[-1]
        pb = latest.get("pb")
        if pb is not None:
            try:
                pb_f = float(pb)
                if pb_f > 0:
                    out["intangible_asset_ratio"] = 1.0 - (1.0 / pb_f)
            except (ValueError, TypeError):
                pass

        return out
