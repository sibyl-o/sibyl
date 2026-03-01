"""
Alpaca API authentication.

Alpaca uses API key + secret header-based authentication.
Paper trading uses paper-api.alpaca.markets.
Live trading uses api.alpaca.markets.

Usage:
    from sibyl.exchanges.alpaca.auth import AlpacaAuth

    auth = AlpacaAuth.from_env()  # Reads ALPACA_API_KEY + ALPACA_API_SECRET
    headers = auth.headers()
    base = auth.base_url  # paper or live
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

logger = logging.getLogger(__name__)

PAPER_BASE_URL = "https://paper-api.alpaca.markets"
LIVE_BASE_URL = "https://api.alpaca.markets"
DATA_BASE_URL = "https://data.alpaca.markets"


@dataclass(frozen=True)
class AlpacaAuth:
    """Generates Alpaca API authentication headers.

    Alpaca authenticates via two headers on every request:
      APCA-API-KEY-ID     -- API key ID (from Alpaca dashboard)
      APCA-API-SECRET-KEY -- API secret key

    Attributes:
        api_key: Alpaca API key ID.
        api_secret: Alpaca API secret key.
        paper: If True, use paper trading endpoint (default True).
    """

    api_key: str
    api_secret: str
    paper: bool = True

    @classmethod
    def from_env(cls) -> AlpacaAuth:
        """Load credentials from environment variables.

        Expects:
            ALPACA_API_KEY     -- API key ID
            ALPACA_API_SECRET  -- API secret key
            ALPACA_PAPER       -- "true" (default) or "false"
        """
        api_key = os.environ.get("ALPACA_API_KEY", "")
        if not api_key:
            raise ValueError("ALPACA_API_KEY environment variable not set")

        api_secret = os.environ.get("ALPACA_API_SECRET", "")
        if not api_secret:
            raise ValueError("ALPACA_API_SECRET environment variable not set")

        paper_str = os.environ.get("ALPACA_PAPER", "true").lower()
        paper = paper_str in ("true", "1", "yes")

        logger.info(
            "Loaded Alpaca API key: %s... (paper=%s)", api_key[:8], paper
        )
        return cls(api_key=api_key, api_secret=api_secret, paper=paper)

    @property
    def base_url(self) -> str:
        """Trading API base URL (paper or live)."""
        return PAPER_BASE_URL if self.paper else LIVE_BASE_URL

    @property
    def data_url(self) -> str:
        """Market data API base URL (same for paper and live)."""
        return DATA_BASE_URL

    def headers(self) -> dict[str, str]:
        """Return authentication headers for Alpaca API requests."""
        return {
            "APCA-API-KEY-ID": self.api_key,
            "APCA-API-SECRET-KEY": self.api_secret,
        }
