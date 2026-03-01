"""
Kraken API authentication.

Kraken uses HMAC-SHA512 with a nonce-based signing scheme.
The API secret is base64-encoded; the HMAC is computed over
``SHA256(nonce + body)`` keyed by the decoded secret, then
the signature is base64-encoded in the ``API-Sign`` header.

Usage:
    from sibyl.exchanges.kraken.auth import KrakenAuth

    auth = KrakenAuth.from_env()
    headers = auth.sign("/0/private/Balance", nonce=..., body="nonce=...")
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

BASE_URL = "https://api.kraken.com"


@dataclass(frozen=True)
class KrakenAuth:
    """Generates Kraken API authentication headers.

    Kraken authenticates private endpoints via two headers:
      API-Key  -- API key (from Kraken dashboard)
      API-Sign -- HMAC-SHA512 signature

    The signature is computed as:
      HMAC-SHA512(base64_decode(secret), url_path + SHA256(nonce + post_data))
    """

    api_key: str
    api_secret: str  # base64-encoded

    @classmethod
    def from_env(cls) -> KrakenAuth:
        """Load credentials from environment variables.

        Expects:
            KRAKEN_API_KEY    -- API key
            KRAKEN_API_SECRET -- API secret (base64-encoded)
        """
        api_key = os.environ.get("KRAKEN_API_KEY", "")
        if not api_key:
            raise ValueError("KRAKEN_API_KEY environment variable not set")

        api_secret = os.environ.get("KRAKEN_API_SECRET", "")
        if not api_secret:
            raise ValueError("KRAKEN_API_SECRET environment variable not set")

        logger.info("Loaded Kraken API key: %s...", api_key[:8])
        return cls(api_key=api_key, api_secret=api_secret)

    def sign(self, url_path: str, nonce: int, post_data: str) -> dict[str, str]:
        """Generate authenticated headers for a private Kraken request.

        Args:
            url_path: API endpoint path (e.g., "/0/private/Balance").
            nonce: Unique nonce (monotonically increasing integer).
            post_data: URL-encoded POST body (must include ``nonce=...``).

        Returns:
            Dict with API-Key and API-Sign headers.
        """
        # SHA256(nonce + post_data)
        sha256_hash = hashlib.sha256(
            (str(nonce) + post_data).encode("utf-8"),
        ).digest()

        # HMAC-SHA512(secret, url_path + sha256_hash)
        secret_bytes = base64.b64decode(self.api_secret)
        hmac_digest = hmac.new(
            secret_bytes,
            url_path.encode("utf-8") + sha256_hash,
            hashlib.sha512,
        ).digest()

        signature = base64.b64encode(hmac_digest).decode("utf-8")

        return {
            "API-Key": self.api_key,
            "API-Sign": signature,
        }

    @staticmethod
    def generate_nonce() -> int:
        """Generate a nonce from current time in microseconds."""
        return int(time.time() * 1_000_000)
