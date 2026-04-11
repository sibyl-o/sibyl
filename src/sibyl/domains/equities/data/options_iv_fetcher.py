"""Fetch and cache options-implied volatility features from an exchange client.

Batch-fetches options chains for liquid equities, computes IV surface
features (ATM vol, skew, term structure, put-call ratios, VRP), and
caches results as parquet for the training pipeline.

Features produced per ticker per date:
    iv_atm_30d          : ATM implied vol for ~30 DTE options
    iv_skew_25d         : (25-delta put IV - 25-delta call IV) / ATM IV
    iv_term_slope       : (60d IV - 30d IV) / 30d IV
    iv_percentile_252d  : percentile rank of current ATM IV over trailing year
    iv_realized_spread  : IV - trailing 21d realized vol (vol risk premium)
    pc_ratio_volume     : put volume / call volume
    pc_ratio_oi         : put OI / call OI

Accepts any client with Alpaca-compatible options methods.  Falls back
to creating an AlpacaClient from env vars if no client is provided.
"""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# Feature names exported by this module
IV_FEATURE_NAMES = [
    "iv_atm_30d",
    "iv_skew_25d",
    "iv_term_slope",
    "iv_percentile_252d",
    "iv_realized_spread",
    "pc_ratio_volume",
    "pc_ratio_oi",
]


class OptionsIVFetcher:
    """Batch-fetch options IV data and compute surface features.

    Designed for the training pipeline: fetches current snapshots, computes
    features, and appends to a per-ticker parquet cache.  For training on
    historical data, accumulate snapshots daily via cron.

    The client must support Alpaca-compatible ``get_options_chain()``
    and ``get_options_snapshot()`` methods.  If no client is provided,
    falls back to creating an AlpacaClient from environment variables.

    Usage:
        fetcher = OptionsIVFetcher(client=exchange_client)
        features = await fetcher.fetch_iv_features("AAPL", spot_price=185.0)
    """

    def __init__(
        self,
        api_key: str = "",
        secret_key: str = "",
        *,
        paper: bool = True,
        cache_dir: str = "data/equities/options_iv",
        client: Any | None = None,
    ) -> None:
        self._api_key = api_key or os.environ.get("ALPACA_API_KEY", "")
        self._secret_key = secret_key or os.environ.get("ALPACA_SECRET_KEY", "")
        self._paper = paper
        self._cache_dir = Path(cache_dir)
        self._client = client

    async def _ensure_client(self):
        """Lazy-init exchange client (defaults to Alpaca if none provided)."""
        if self._client is None:
            from sibyl.exchanges.alpaca.client import AlpacaClient

            self._client = AlpacaClient(
                api_key=self._api_key,
                secret_key=self._secret_key,
                paper=self._paper,
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()

    async def fetch_iv_features(
        self,
        ticker: str,
        spot_price: float,
        *,
        realized_vol_21d: float | None = None,
        iv_history: list[float] | None = None,
    ) -> dict[str, float]:
        """Fetch options chain and compute IV surface features.

        Args:
            ticker: Underlying symbol (e.g. "AAPL").
            spot_price: Current spot price for moneyness calculation.
            realized_vol_21d: Trailing 21-day realized vol (annualized).
            iv_history: Historical ATM IV values for percentile calc.

        Returns:
            Dict of feature_name -> value.  NaN for unavailable features.
        """
        NAN = float("nan")
        result = {name: NAN for name in IV_FEATURE_NAMES}

        await self._ensure_client()
        assert self._client is not None

        today = date.today()
        ticker = ticker.upper()

        try:
            # Fetch options expiring in next 10-90 days
            calls = await self._client.get_options_chain(
                ticker,
                expiration_date_gte=(today + timedelta(days=10)).isoformat(),
                expiration_date_lte=(today + timedelta(days=90)).isoformat(),
                option_type="call",
                limit=100,
            )
            puts = await self._client.get_options_chain(
                ticker,
                expiration_date_gte=(today + timedelta(days=10)).isoformat(),
                expiration_date_lte=(today + timedelta(days=90)).isoformat(),
                option_type="put",
                limit=100,
            )
        except Exception:
            logger.debug("Options chain fetch failed for %s", ticker, exc_info=True)
            return result

        if not calls and not puts:
            return result

        # Get snapshots with IV data
        all_symbols = [c.symbol for c in calls if hasattr(c, "symbol")] + [
            p.symbol for p in puts if hasattr(p, "symbol")
        ]

        if not all_symbols:
            return result

        snapshots = {}
        try:
            for i in range(0, len(all_symbols), 20):
                batch = all_symbols[i : i + 20]
                batch_snaps = await self._client.get_options_snapshot(batch)
                snapshots.update(batch_snaps)
        except Exception:
            logger.debug("Options snapshot failed for %s", ticker, exc_info=True)
            return result

        if not snapshots:
            return result

        # Build structured data from snapshots
        call_data: list[dict] = []
        put_data: list[dict] = []
        call_vol_total = 0
        put_vol_total = 0
        call_oi_total = 0
        put_oi_total = 0

        # Map contract symbols to their metadata
        contract_map = {}
        for c in calls:
            contract_map[c.symbol] = c
        for p in puts:
            contract_map[p.symbol] = p

        for sym, snap in snapshots.items():
            iv = getattr(snap, "implied_volatility", None)
            vol = getattr(snap, "volume", 0) or 0
            oi = getattr(snap, "open_interest", 0) or 0

            if iv is None or iv <= 0:
                continue

            contract = contract_map.get(sym)
            if contract is None:
                continue

            strike = contract.strike_price
            exp_date = contract.expiration_date
            dte = (date.fromisoformat(exp_date) - today).days
            if dte <= 0:
                continue

            # Moneyness: ln(K/S)
            moneyness = np.log(strike / spot_price) if spot_price > 0 else 0.0

            entry = {
                "strike": strike,
                "dte": dte,
                "iv": iv,
                "volume": vol,
                "oi": oi,
                "moneyness": moneyness,
            }

            if contract.option_type == "call":
                call_data.append(entry)
                call_vol_total += vol
                call_oi_total += oi
            else:
                put_data.append(entry)
                put_vol_total += vol
                put_oi_total += oi

        # --- Compute features ---

        # Put-call ratios
        if call_vol_total > 0:
            result["pc_ratio_volume"] = put_vol_total / call_vol_total
        if call_oi_total > 0:
            result["pc_ratio_oi"] = put_oi_total / call_oi_total

        # ATM IV (30d): closest-to-ATM call with DTE near 30
        atm_iv_30d = self._find_atm_iv(call_data, target_dte=30)
        if atm_iv_30d is not None:
            result["iv_atm_30d"] = atm_iv_30d

        # IV skew: (25-delta put IV - 25-delta call IV) / ATM IV
        skew = self._compute_skew(call_data, put_data, spot_price)
        if skew is not None and atm_iv_30d is not None and atm_iv_30d > 0:
            result["iv_skew_25d"] = skew / atm_iv_30d

        # Term structure slope: (60d IV - 30d IV) / 30d IV
        atm_iv_60d = self._find_atm_iv(call_data, target_dte=60)
        if atm_iv_30d is not None and atm_iv_60d is not None and atm_iv_30d > 0:
            result["iv_term_slope"] = (atm_iv_60d - atm_iv_30d) / atm_iv_30d

        # IV percentile (rank vs historical)
        if iv_history and atm_iv_30d is not None:
            below = sum(1 for h in iv_history if h <= atm_iv_30d)
            result["iv_percentile_252d"] = below / len(iv_history)

        # Vol risk premium: IV - realized vol
        if atm_iv_30d is not None and realized_vol_21d is not None:
            result["iv_realized_spread"] = atm_iv_30d - realized_vol_21d

        return result

    def _find_atm_iv(
        self, options: list[dict], target_dte: int, dte_tolerance: int = 15
    ) -> float | None:
        """Find ATM implied vol for options near target DTE."""
        candidates = [o for o in options if abs(o["dte"] - target_dte) <= dte_tolerance]
        if not candidates:
            return None

        # Sort by absolute moneyness (closest to ATM)
        candidates.sort(key=lambda o: abs(o["moneyness"]))
        # Take up to 3 closest-to-ATM and average
        atm = candidates[:3]
        return float(np.mean([o["iv"] for o in atm]))

    def _compute_skew(
        self,
        calls: list[dict],
        puts: list[dict],
        spot: float,
        target_dte: int = 30,
        dte_tolerance: int = 15,
    ) -> float | None:
        """Compute 25-delta skew: OTM put IV - OTM call IV.

        Approximates 25-delta by selecting options at ~5% OTM.
        """
        near_calls = [c for c in calls if abs(c["dte"] - target_dte) <= dte_tolerance]
        near_puts = [p for p in puts if abs(p["dte"] - target_dte) <= dte_tolerance]

        if not near_calls or not near_puts:
            return None

        # ~25-delta approximation: 5% OTM
        otm_call_target = np.log(1.05)  # ~5% OTM call
        otm_put_target = np.log(0.95)  # ~5% OTM put

        # Find closest call to 5% OTM
        near_calls.sort(key=lambda c: abs(c["moneyness"] - otm_call_target))
        call_iv = near_calls[0]["iv"] if near_calls else None

        # Find closest put to 5% OTM
        near_puts.sort(key=lambda p: abs(p["moneyness"] - otm_put_target))
        put_iv = near_puts[0]["iv"] if near_puts else None

        if call_iv is not None and put_iv is not None:
            return float(put_iv - call_iv)
        return None

    async def fetch_and_cache(
        self,
        ticker: str,
        spot_price: float,
        *,
        realized_vol_21d: float | None = None,
    ) -> dict[str, float]:
        """Fetch IV features and append to parquet cache."""
        features = await self.fetch_iv_features(
            ticker, spot_price, realized_vol_21d=realized_vol_21d
        )

        # Append to cache
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = self._cache_dir / f"{ticker}.parquet"

        row = {"date": pd.Timestamp.now(tz="UTC").normalize(), **features}
        new_df = pd.DataFrame([row])

        if cache_path.exists():
            try:
                existing = pd.read_parquet(cache_path)
                # Deduplicate by date
                combined = pd.concat([existing, new_df], ignore_index=True)
                combined = combined.drop_duplicates(subset=["date"], keep="last")
                combined.to_parquet(cache_path, index=False)
            except Exception:
                new_df.to_parquet(cache_path, index=False)
        else:
            new_df.to_parquet(cache_path, index=False)

        return features

    def load_cached(self, ticker: str) -> pd.DataFrame:
        """Load cached IV features for a ticker."""
        cache_path = self._cache_dir / f"{ticker.upper()}.parquet"
        if cache_path.exists():
            try:
                return pd.read_parquet(cache_path)
            except Exception:
                return pd.DataFrame()
        return pd.DataFrame()

    @staticmethod
    def compute_features_from_prices(
        prices: pd.DataFrame,
    ) -> dict[str, float]:
        """Compute realized vol and other price-based IV inputs.

        Can be used when options data is unavailable to still provide
        the realized vol component for VRP calculation.

        Args:
            prices: OHLCV DataFrame with 'close' column.

        Returns:
            Dict with realized_vol_21d (annualized).
        """
        NAN = float("nan")
        if prices.empty or len(prices) < 22:
            return {"realized_vol_21d": NAN}

        close = prices["close"].values[-22:]
        log_returns = np.diff(np.log(close))
        realized_vol = float(np.std(log_returns) * np.sqrt(252))
        return {"realized_vol_21d": realized_vol}
