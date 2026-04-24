"""Bybit v5 API authentication.

Bybit v5 uses HMAC-SHA256 with a timestamp + recv_window nonce scheme.
The signature is computed over ``timestamp + api_key + recv_window + payload``
and placed in the ``X-BAPI-SIGN`` header.

Reference: https://bybit-exchange.github.io/docs/v5/guide

Usage:
    from sibyl.exchanges.bybit.auth import BybitAuth

    auth = BybitAuth.from_env()
    headers = auth.sign_headers(payload_str)
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

MAINNET_URL = "https://api.bybit.com"
TESTNET_URL = "https://api-testnet.bybit.com"

# Default recv_window: max time in ms the server will accept the request
# after its generated timestamp. 5000 is Bybit's recommended default.
DEFAULT_RECV_WINDOW_MS = 5000


@dataclass(frozen=True)
class BybitAuth:
    """Generates Bybit v5 authenticated request headers.

    All private endpoints require five headers:
      X-BAPI-API-KEY      — API key
      X-BAPI-TIMESTAMP    — epoch ms at request creation
      X-BAPI-RECV-WINDOW  — validity window in ms
      X-BAPI-SIGN         — HMAC-SHA256 of timestamp+key+recv_window+payload
      X-BAPI-SIGN-TYPE    — "2" for HMAC-SHA256 (v5 default)
    """

    api_key: str
    api_secret: str
    testnet: bool = False
    recv_window_ms: int = DEFAULT_RECV_WINDOW_MS

    @property
    def base_url(self) -> str:
        return TESTNET_URL if self.testnet else MAINNET_URL

    @classmethod
    def from_env(cls, testnet: bool | None = None) -> BybitAuth:
        """Load credentials from BYBIT_API_KEY + BYBIT_API_SECRET.

        Args:
            testnet: If None, respects BYBIT_TESTNET env var (default True
                until operator has paper-validated on testnet).
        """
        api_key = os.environ.get("BYBIT_API_KEY", "")
        if not api_key:
            raise ValueError("BYBIT_API_KEY environment variable not set")
        api_secret = os.environ.get("BYBIT_API_SECRET", "")
        if not api_secret:
            raise ValueError("BYBIT_API_SECRET environment variable not set")
        if testnet is None:
            testnet = os.environ.get("BYBIT_TESTNET", "true").lower() in ("1", "true", "yes")
        logger.info(
            "Loaded Bybit API key: %s... (testnet=%s)", api_key[:8], testnet
        )
        return cls(api_key=api_key, api_secret=api_secret, testnet=testnet)

    def sign_headers(self, payload: str, timestamp_ms: int | None = None) -> dict[str, str]:
        """Generate authenticated headers for a request.

        Args:
            payload: The exact string that will be sent as body (POST) or
                query-string (GET, no leading '?'). Must be byte-for-byte
                what goes on the wire — Bybit re-signs server-side.
            timestamp_ms: Explicit timestamp for deterministic tests.
                Defaults to ``int(time.time() * 1000)``.

        Returns:
            Headers ready to merge into the httpx request.
        """
        if timestamp_ms is None:
            timestamp_ms = int(time.time() * 1000)
        pre_sign = f"{timestamp_ms}{self.api_key}{self.recv_window_ms}{payload}"
        sig = hmac.new(
            self.api_secret.encode("utf-8"),
            pre_sign.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return {
            "X-BAPI-API-KEY": self.api_key,
            "X-BAPI-TIMESTAMP": str(timestamp_ms),
            "X-BAPI-RECV-WINDOW": str(self.recv_window_ms),
            "X-BAPI-SIGN": sig,
            "X-BAPI-SIGN-TYPE": "2",
        }
