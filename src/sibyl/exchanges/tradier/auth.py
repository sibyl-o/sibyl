"""
Tradier API authentication.

Tradier uses a single OAuth bearer *access token* (no separate secret) plus an
account number that scopes account-level endpoints (balances/positions/orders).
There are two fully separate environments, each with its OWN base host AND its
own tokens — a sandbox token will NOT work against production and vice versa:

    sandbox     https://sandbox.tradier.com/v1   (delayed data + paper trading)
    production  https://api.tradier.com/v1       (real-money / live data)

Unlike Alpaca, market-data and trading share the same host, so there is a
single ``base_url`` (no separate data endpoint).

Usage:
    from sibyl.exchanges.tradier.auth import TradierAuth

    auth = TradierAuth.from_env()   # TRADIER_ACCESS_TOKEN + TRADIER_ACCOUNT_ID
    headers = auth.headers()
    base = auth.base_url            # sandbox or production
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

logger = logging.getLogger(__name__)

SANDBOX_BASE_URL = "https://sandbox.tradier.com/v1"
LIVE_BASE_URL = "https://api.tradier.com/v1"


@dataclass(frozen=True)
class TradierAuth:
    """Generates Tradier API authentication headers.

    Tradier authenticates every request with a single header::

        Authorization: Bearer <access_token>
        Accept: application/json

    Attributes:
        access_token: Tradier OAuth access token (a.k.a. "API key").
        account_id: Tradier account number (e.g. "VA35727637"). Scopes the
            /accounts/{id}/* endpoints.
        sandbox: If True, use the sandbox endpoint + delayed data / paper
            trading (default True — matches Alpaca's paper-first default).
    """

    access_token: str
    account_id: str
    sandbox: bool = True

    @classmethod
    def from_env(cls) -> TradierAuth:
        """Load credentials from environment variables.

        Expects:
            TRADIER_ACCESS_TOKEN  -- OAuth access token (``TRADIER_API_KEY`` is
                                     accepted as an alias for ergonomics)
            TRADIER_ACCOUNT_ID    -- account number (scopes account endpoints)
            TRADIER_SANDBOX       -- "true" (default) or "false"

        Raises:
            ValueError: if the token or account id is missing.
        """
        token = os.environ.get("TRADIER_ACCESS_TOKEN") or os.environ.get("TRADIER_API_KEY", "")
        if not token:
            raise ValueError(
                "TRADIER_ACCESS_TOKEN (or TRADIER_API_KEY) environment variable not set"
            )

        account_id = os.environ.get("TRADIER_ACCOUNT_ID", "")
        if not account_id:
            raise ValueError("TRADIER_ACCOUNT_ID environment variable not set")

        sandbox_str = os.environ.get("TRADIER_SANDBOX", "true").lower()
        sandbox = sandbox_str in ("true", "1", "yes")

        logger.info(
            "Loaded Tradier access token: %s... (account=%s, sandbox=%s)",
            token[:8],
            account_id,
            sandbox,
        )
        return cls(access_token=token, account_id=account_id, sandbox=sandbox)

    @property
    def base_url(self) -> str:
        """API base URL (sandbox or production). Data + trading share one host."""
        return SANDBOX_BASE_URL if self.sandbox else LIVE_BASE_URL

    def headers(self) -> dict[str, str]:
        """Return authentication headers for Tradier API requests."""
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
        }
