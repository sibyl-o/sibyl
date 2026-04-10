"""
HMAC-SHA256 authentication for the Polymarket CLOB API.

Polymarket L2 authentication requires five headers on every authenticated request:
  POLY_ADDRESS       — Polygon wallet address
  POLY_SIGNATURE     — HMAC-SHA256 signature (base64url-encoded)
  POLY_TIMESTAMP     — Unix timestamp (string)
  POLY_API_KEY       — API key (UUID)
  POLY_PASSPHRASE    — Passphrase (sent with every request)

Signature construction:
  secret_bytes = base64url_decode(api_secret)
  message = f"{timestamp}{METHOD}{path}" [+ body_json if present]
  signature = base64url_encode(hmac_sha256(secret_bytes, message))

Usage:
    from sibyl.exchanges.polymarket.auth import PolymarketAuth

    auth = PolymarketAuth.from_env()
    headers = auth.sign("POST", "/order", body='{"order": ...}')
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PolymarketAuth:
    """Generates Polymarket CLOB API authentication headers via HMAC-SHA256.

    Attributes:
        api_key: Polymarket API key (UUID, displayed in dashboard).
        api_secret: Base64url-encoded HMAC secret.
        passphrase: Passphrase sent with every request.
        address: Polygon wallet address (checksummed).
    """

    api_key: str
    api_secret: str
    passphrase: str
    address: str

    @classmethod
    def from_env(cls) -> PolymarketAuth:
        """Load credentials from environment variables.

        Expects:
            POLYMARKET_API_KEY       — API key (UUID)
            POLYMARKET_API_SECRET    — Base64url-encoded HMAC secret
            POLYMARKET_PASSPHRASE    — Passphrase
            POLYMARKET_ADDRESS       — Polygon wallet address
        """
        api_key = os.environ.get("POLYMARKET_API_KEY", "")
        if not api_key:
            raise ValueError("POLYMARKET_API_KEY environment variable not set")

        api_secret = os.environ.get("POLYMARKET_API_SECRET", "")
        if not api_secret:
            raise ValueError("POLYMARKET_API_SECRET environment variable not set")

        passphrase = os.environ.get("POLYMARKET_PASSPHRASE", "")
        if not passphrase:
            raise ValueError("POLYMARKET_PASSPHRASE environment variable not set")

        address = os.environ.get("POLYMARKET_ADDRESS", "")
        if not address:
            raise ValueError("POLYMARKET_ADDRESS environment variable not set")

        logger.info("Loaded Polymarket API key: %s...", api_key[:8])
        return cls(
            api_key=api_key,
            api_secret=api_secret,
            passphrase=passphrase,
            address=address,
        )

    def sign(
        self, method: str, path: str, body: str = "", timestamp: int | None = None
    ) -> dict[str, str]:
        """Generate authentication headers for a Polymarket API request.

        Args:
            method: HTTP method (GET, POST, DELETE, etc.).
            path: Request path (e.g., "/order").
            body: JSON request body string. Empty for GET requests.
            timestamp: Unix timestamp in seconds. Auto-generated if None.

        Returns:
            Dict of headers to include in the request.
        """
        if timestamp is None:
            timestamp = int(time.time())

        ts_str = str(timestamp)

        # Build HMAC message: timestamp + METHOD + path [+ body]
        message = ts_str + method.upper() + path
        if body:
            # Polymarket expects the body as-is (JSON with double quotes).
            # Do NOT replace quotes — the body should already be valid JSON.
            # A previous implementation replaced single → double quotes,
            # which would corrupt JSON values containing apostrophes.
            message += body

        # Decode the base64url-encoded secret
        secret_bytes = base64.urlsafe_b64decode(self.api_secret)

        # Compute HMAC-SHA256
        h = hmac.new(secret_bytes, message.encode("utf-8"), hashlib.sha256)
        signature = base64.urlsafe_b64encode(h.digest()).decode("utf-8")

        return {
            "POLY_ADDRESS": self.address,
            "POLY_SIGNATURE": signature,
            "POLY_TIMESTAMP": ts_str,
            "POLY_API_KEY": self.api_key,
            "POLY_PASSPHRASE": self.passphrase,
        }
