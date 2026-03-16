"""Institutional ownership and flow signals for alpha generation.

Combines insider transaction activity (Form 4 filings), institutional
holdings data (13F filings), and fund flow momentum into a composite
ownership signal suitable for feature extraction.

Usage:
    gen = OwnershipSignalGenerator()
    signals = gen.compute(insider_txns_df, institutional_holdings_df)
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class OwnershipConfig:
    """Configuration for ownership signal computation."""

    insider_windows: tuple[int, ...] = (30, 90, 180)
    institutional_lookback: int = 4  # quarters
    flow_momentum_window: int = 63  # trading days (~3 months)
    composite_weights: tuple[float, float, float] = (0.4, 0.3, 0.3)
    """Weights for (insider_buy_ratio, institutional_change, smart_money_flow)."""


@dataclass
class OwnershipSignals:
    """Container for computed ownership signals."""

    insider_buy_ratio: float = 0.5
    """Buys / (buys + sells) over the primary window."""

    insider_net_shares: float = 0.0
    """Net insider shares traded (positive = net buying)."""

    institutional_change: float = 0.0
    """Quarter-over-quarter change in total institutional ownership."""

    n_institutional_buyers: float = 0
    """Number of institutions that increased holdings."""

    n_institutional_sellers: float = 0
    """Number of institutions that decreased holdings."""

    concentration_hhi: float = 0.0
    """Herfindahl-Hirschman Index of top holders."""

    smart_money_flow: float = 0.0
    """Flow-weighted momentum signal."""

    composite_signal: float = 0.0
    """Weighted average of normalized component signals."""


class OwnershipSignalGenerator:
    """Generate ownership and institutional flow signals.

    Combines insider transaction data with institutional holdings to
    produce alpha signals.  All computation is offline-friendly (no
    network calls) -- callers must supply the raw DataFrames.

    Parameters
    ----------
    config:
        Tuning knobs.  Uses sensible defaults when *None*.
    """

    def __init__(self, config: OwnershipConfig | None = None) -> None:
        self._config = config or OwnershipConfig()

    @property
    def config(self) -> OwnershipConfig:
        return self._config

    # ------------------------------------------------------------------ #
    #  Main entry point                                                    #
    # ------------------------------------------------------------------ #

    def compute(
        self,
        insider_txns: pd.DataFrame,
        institutional_holdings: pd.DataFrame | None = None,
        as_of_date: str | None = None,
    ) -> OwnershipSignals:
        """Compute the full set of ownership signals.

        Parameters
        ----------
        insider_txns:
            DataFrame with columns ``['date', 'transaction_type',
            'shares', 'value']``.  ``transaction_type`` should be
            ``'buy'`` or ``'sell'``.
        institutional_holdings:
            Optional DataFrame with columns ``['quarter', 'holder',
            'shares']``.  Quarters should be sortable strings such as
            ``'2025Q4'``.
        as_of_date:
            If provided, only insider transactions on or before this
            date are considered.  Format ``'YYYY-MM-DD'``.

        Returns
        -------
        OwnershipSignals
            Populated dataclass with all signal fields.
        """
        signals = OwnershipSignals()

        # --- Insider activity (primary window = first entry) ---
        primary_window = self._config.insider_windows[0] if self._config.insider_windows else 90
        insider_data = self.insider_activity(insider_txns, primary_window, as_of_date)
        signals.insider_buy_ratio = insider_data["buy_ratio"]
        signals.insider_net_shares = insider_data["net_shares"]

        # --- Institutional momentum ---
        if institutional_holdings is not None and not institutional_holdings.empty:
            inst = self.institutional_momentum(institutional_holdings)
            signals.institutional_change = inst["institutional_change"]
            signals.n_institutional_buyers = inst["n_buyers"]
            signals.n_institutional_sellers = inst["n_sellers"]

            if "shares" in institutional_holdings.columns:
                latest_q = institutional_holdings["quarter"].max()
                latest_shares = institutional_holdings.loc[
                    institutional_holdings["quarter"] == latest_q, "shares"
                ].values
                signals.concentration_hhi = self.concentration_index(latest_shares)

        # --- Composite signal ---
        signals.composite_signal = self._composite(signals)

        return signals

    # ------------------------------------------------------------------ #
    #  Component methods                                                   #
    # ------------------------------------------------------------------ #

    def insider_activity(
        self,
        txns: pd.DataFrame,
        window: int,
        as_of_date: str | None = None,
    ) -> dict[str, float]:
        """Compute insider buy/sell activity within *window* days.

        Parameters
        ----------
        txns:
            Insider transaction DataFrame.
        window:
            Number of calendar days to look back.
        as_of_date:
            Reference date (defaults to today).

        Returns
        -------
        dict
            ``buy_ratio`` in [0, 1], ``net_shares`` (signed float).
        """
        defaults = {"buy_ratio": 0.5, "net_shares": 0.0}

        if txns is None or txns.empty:
            return defaults

        if "date" not in txns.columns or "transaction_type" not in txns.columns:
            return defaults

        df = txns.copy()

        # Ensure date column is datetime.
        df["date"] = pd.to_datetime(df["date"], errors="coerce")
        df = df.dropna(subset=["date"])

        if df.empty:
            return defaults

        # Apply as_of_date filter.
        if as_of_date is not None:
            ref = pd.Timestamp(as_of_date)
        else:
            ref = df["date"].max()

        cutoff = ref - pd.Timedelta(days=window)
        df = df[(df["date"] >= cutoff) & (df["date"] <= ref)]

        if df.empty:
            return defaults

        shares_col = "shares" if "shares" in df.columns else None
        buys = df[df["transaction_type"] == "buy"]
        sells = df[df["transaction_type"] == "sell"]

        n_buys = len(buys)
        n_sells = len(sells)
        total = n_buys + n_sells

        buy_ratio = n_buys / total if total > 0 else 0.5

        if shares_col:
            buy_shares = buys[shares_col].sum()
            sell_shares = sells[shares_col].sum()
            net_shares = float(buy_shares - sell_shares)
        else:
            net_shares = float(n_buys - n_sells)

        return {"buy_ratio": float(buy_ratio), "net_shares": net_shares}

    def institutional_momentum(
        self,
        holdings: pd.DataFrame,
    ) -> dict[str, float]:
        """Compute quarter-over-quarter institutional momentum.

        Parameters
        ----------
        holdings:
            DataFrame with ``['quarter', 'holder', 'shares']``.

        Returns
        -------
        dict
            ``institutional_change`` (fractional QoQ), ``n_buyers``,
            ``n_sellers``.
        """
        defaults: dict[str, float] = {
            "institutional_change": 0.0,
            "n_buyers": 0,
            "n_sellers": 0,
        }

        if holdings is None or holdings.empty:
            return defaults

        required = {"quarter", "holder", "shares"}
        if not required.issubset(holdings.columns):
            return defaults

        quarters = sorted(holdings["quarter"].unique())
        if len(quarters) < 2:
            return defaults

        lookback = self._config.institutional_lookback
        recent = quarters[-lookback:] if len(quarters) >= lookback else quarters
        if len(recent) < 2:
            return defaults

        latest_q = recent[-1]
        prev_q = recent[-2]

        latest = holdings[holdings["quarter"] == latest_q]
        prev = holdings[holdings["quarter"] == prev_q]

        latest_total = latest["shares"].sum()
        prev_total = prev["shares"].sum()

        if prev_total > 0:
            change = (latest_total - prev_total) / prev_total
        else:
            change = 0.0

        # Per-holder changes for buyer/seller counts.
        latest_map = dict(zip(latest["holder"], latest["shares"]))
        prev_map = dict(zip(prev["holder"], prev["shares"]))
        all_holders = set(latest_map) | set(prev_map)

        n_buyers = 0
        n_sellers = 0
        for h in all_holders:
            cur = latest_map.get(h, 0)
            prv = prev_map.get(h, 0)
            if cur > prv:
                n_buyers += 1
            elif cur < prv:
                n_sellers += 1

        return {
            "institutional_change": float(change),
            "n_buyers": n_buyers,
            "n_sellers": n_sellers,
        }

    @staticmethod
    def concentration_index(shares: np.ndarray) -> float:
        """Compute the Herfindahl-Hirschman Index for holder shares.

        Parameters
        ----------
        shares:
            Array of share counts per holder.

        Returns
        -------
        float
            HHI in [0, 1].  A single holder yields 1.0; N equal
            holders yield 1/N.
        """
        arr = np.asarray(shares, dtype=np.float64)
        total = arr.sum()
        if total <= 0 or len(arr) == 0:
            return 0.0

        fractions = arr / total
        hhi = float(np.sum(fractions**2))
        return hhi

    @staticmethod
    def smart_money_signal(flows: np.ndarray, returns: np.ndarray) -> float:
        """Compute a flow-weighted momentum signal.

        Measures the correlation between institutional flow changes and
        subsequent returns over a rolling window.

        Parameters
        ----------
        flows:
            Array of periodic institutional flow changes.
        returns:
            Array of corresponding period returns.

        Returns
        -------
        float
            Pearson correlation in [-1, 1], or 0.0 if insufficient data.
        """
        f = np.asarray(flows, dtype=np.float64)
        r = np.asarray(returns, dtype=np.float64)

        # Align lengths.
        n = min(len(f), len(r))
        if n < 3:
            return 0.0

        f = f[:n]
        r = r[:n]

        # Remove NaN/inf.
        mask = np.isfinite(f) & np.isfinite(r)
        f = f[mask]
        r = r[mask]

        if len(f) < 3:
            return 0.0

        f_std = np.std(f)
        r_std = np.std(r)
        if f_std < 1e-12 or r_std < 1e-12:
            return 0.0

        corr = float(np.corrcoef(f, r)[0, 1])
        if not np.isfinite(corr):
            return 0.0

        return corr

    # ------------------------------------------------------------------ #
    #  Internals                                                           #
    # ------------------------------------------------------------------ #

    def _composite(self, signals: OwnershipSignals) -> float:
        """Weighted average of normalised component signals.

        Components:
        1. insider_buy_ratio -- already in [0, 1], centre at 0.5
        2. institutional_change -- clipped to [-1, 1]
        3. smart_money_flow -- already in [-1, 1]

        All mapped to [-1, 1] before weighting.
        """
        w = self._config.composite_weights
        if len(w) < 3:
            return 0.0

        # insider: [0,1] -> [-1,1]
        c1 = (signals.insider_buy_ratio - 0.5) * 2.0

        # institutional change: clip to [-1,1]
        c2 = float(np.clip(signals.institutional_change, -1.0, 1.0))

        # smart money flow: already [-1,1]
        c3 = float(np.clip(signals.smart_money_flow, -1.0, 1.0))

        total_w = sum(w[:3])
        if total_w <= 0:
            return 0.0

        composite = (w[0] * c1 + w[1] * c2 + w[2] * c3) / total_w
        return float(composite)
