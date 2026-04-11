"""
Public.com API authentication.

Public.com uses API secret key authentication. The secret is exchanged for
a short-lived Bearer token (5-1440 min validity) via the official SDK. Token
lifecycle (creation, caching, auto-refresh) is handled entirely by the SDK's
ApiKeyAuthConfig / AsyncPublicApiClient — this module just holds credentials
and provides factory methods.

Usage:
    from sibyl.exchanges.public.auth import PublicAuth

    auth = PublicAuth.from_env()  # Reads PUBLIC_API_SECRET + PUBLIC_ACCOUNT_ID
    sdk_client = AsyncPublicApiClient(
        auth_config=auth.sdk_auth_config,
        config=auth.sdk_client_config,
    )
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from public_api_sdk import ApiKeyAuthConfig
from public_api_sdk import (
    AsyncPublicApiClientConfiguration,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PublicAuth:
    """Public.com API credentials.

    Unlike other Sibyl exchange auth classes (which produce HTTP headers or
    signing artifacts), this simply wraps the credentials needed by the
    official ``publicdotcom-py`` SDK. The SDK handles token exchange and
    refresh internally.

    Attributes:
        api_secret: API secret key from Public.com settings.
        account_id: Brokerage account ID (required for most API endpoints).
        validity_minutes: Token validity in minutes (5-1440, default 15).
    """

    api_secret: str
    account_id: str
    validity_minutes: int = 15

    @classmethod
    def from_env(cls) -> PublicAuth:
        """Load credentials from environment variables.

        Expects:
            PUBLIC_API_SECRET  -- API secret key
            PUBLIC_ACCOUNT_ID  -- Brokerage account ID
        """
        api_secret = os.environ.get("PUBLIC_API_SECRET", "")
        if not api_secret:
            raise ValueError("PUBLIC_API_SECRET environment variable not set")

        account_id = os.environ.get("PUBLIC_ACCOUNT_ID", "")
        if not account_id:
            raise ValueError("PUBLIC_ACCOUNT_ID environment variable not set")

        logger.info(
            "Loaded Public.com API key: %s... (account=%s)",
            api_secret[:4],
            account_id,
        )
        return cls(api_secret=api_secret, account_id=account_id)

    @property
    def sdk_auth_config(self) -> ApiKeyAuthConfig:
        """Create an SDK ApiKeyAuthConfig for token exchange."""
        return ApiKeyAuthConfig(
            api_secret_key=self.api_secret,
            validity_minutes=self.validity_minutes,
        )

    @property
    def sdk_client_config(self) -> AsyncPublicApiClientConfiguration:
        """Create an SDK client configuration with the default account."""
        return AsyncPublicApiClientConfiguration(
            default_account_number=self.account_id,
        )
