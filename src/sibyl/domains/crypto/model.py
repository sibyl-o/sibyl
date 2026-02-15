"""
Crypto prediction model -- baseline implied volatility digital option.

Initial implementation uses a Black-Scholes digital option price as the
baseline probability estimate:
    P(price > strike at expiry) = N(d2)
where d2 = (ln(S/K) + (r - sigma^2/2)*T) / (sigma * sqrt(T))

This is the calibrated prior -- what the market already prices in.
Phase 7 replaces this with an ML model that captures momentum regimes,
volatility clustering, and other signals the market doesn't fully price.

Usage:
    from sibyl.domains.crypto.model import CryptoPredictionModel

    model = CryptoPredictionModel()
    model.load()
    prob = model.predict("KXBTC-260215-T95000", metadata)
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime
from typing import Any

from sibyl.domains.base import ContractMetadata, PredictionModel

logger = logging.getLogger(__name__)

# Default parameters
DEFAULT_BTC_PRICE = 97_000.0  # Reasonable BTC price as of Feb 2026
DEFAULT_ETH_PRICE = 2_700.0
DEFAULT_BTC_VOL = 0.65  # Annualized realized vol (~65% for BTC)
DEFAULT_ETH_VOL = 0.75  # ETH slightly more volatile
DEFAULT_RISK_FREE = 0.045  # ~4.5% risk-free rate


def _normal_cdf(x: float) -> float:
    """Standard normal CDF using math.erfc."""
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


class CryptoPredictionModel(PredictionModel):
    """Baseline crypto model using implied volatility digital option pricing.

    For each contract, computes:
        P(price > strike at expiry) using Black-Scholes digital option
    """

    def __init__(
        self,
        model_dir: str = "",
        *,
        btc_price: float = DEFAULT_BTC_PRICE,
        eth_price: float = DEFAULT_ETH_PRICE,
        btc_vol: float = DEFAULT_BTC_VOL,
        eth_vol: float = DEFAULT_ETH_VOL,
        risk_free_rate: float = DEFAULT_RISK_FREE,
    ) -> None:
        self._model_dir = model_dir
        self._spot_prices = {"BTC": btc_price, "ETH": eth_price}
        self._vols = {"BTC": btc_vol, "ETH": eth_vol}
        self._r = risk_free_rate
        self._loaded = False

    def load(self) -> None:
        """Load model. For baseline, this is a no-op (parametric model)."""
        self._loaded = True
        logger.info(
            "Crypto baseline model loaded (BTC=$%.0f vol=%.0f%%, ETH=$%.0f vol=%.0f%%)",
            self._spot_prices["BTC"], self._vols["BTC"] * 100,
            self._spot_prices["ETH"], self._vols["ETH"] * 100,
        )

    def unload(self) -> None:
        self._loaded = False

    def set_spot_price(self, asset: str, price: float) -> None:
        """Update the spot price for an asset (for live trading)."""
        self._spot_prices[asset.upper()] = price

    def set_volatility(self, asset: str, vol: float) -> None:
        """Update the volatility for an asset."""
        self._vols[asset.upper()] = vol

    def predict(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> float:
        result = self.predict_full(contract_id, metadata, **context)
        return float(result.get("probability", 0.5))

    def predict_full(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> dict[str, Any]:
        if not self._loaded:
            self.load()

        asset = metadata.extra.get("asset", "BTC")
        strike = metadata.extra.get("strike", 0)
        contract_type = metadata.contract_type

        # Get spot price and volatility
        spot = self._spot_prices.get(asset, DEFAULT_BTC_PRICE)
        vol = self._vols.get(asset, DEFAULT_BTC_VOL)

        # Compute time to expiry
        tte = self._time_to_expiry(metadata)

        if tte <= 0 or strike <= 0 or spot <= 0:
            return {
                "probability": 0.5,
                "confidence": 0.0,
                "model_type": "crypto_baseline",
                "error": "invalid parameters",
            }

        # Black-Scholes d2
        d2 = (math.log(spot / strike) + (self._r - 0.5 * vol**2) * tte) / (
            vol * math.sqrt(tte)
        )

        if contract_type == "price_above":
            prob = _normal_cdf(d2)
        elif contract_type == "price_below":
            prob = 1.0 - _normal_cdf(d2)
        else:
            prob = 0.5

        prob = max(0.01, min(0.99, prob))

        # Confidence inversely proportional to time-to-expiry
        # Short-dated = higher confidence, long-dated = lower
        confidence = max(0.1, min(0.8, 1.0 / (1.0 + tte * 365)))

        return {
            "probability": prob,
            "confidence": confidence,
            "model_type": "crypto_baseline",
            "asset": asset,
            "spot": spot,
            "strike": strike,
            "vol": vol,
            "tte_years": round(tte, 6),
            "d2": round(d2, 4),
        }

    def _time_to_expiry(self, metadata: ContractMetadata) -> float:
        """Compute time to expiry in years from metadata."""
        year = metadata.extra.get("expiry_year", 2026)
        month = metadata.extra.get("expiry_month", 6)
        day = metadata.extra.get("expiry_day", 15)

        try:
            expiry = datetime(year, month, day, 23, 59, 59, tzinfo=UTC)
        except ValueError:
            return 0.0

        now = datetime.now(UTC)
        delta = expiry - now
        days = delta.total_seconds() / 86400.0
        return max(0.0, days / 365.25)
