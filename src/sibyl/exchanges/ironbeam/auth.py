"""Ironbeam auth — username + API key → Bearer token (no local gateway daemon).

The win over IBKR: a stateless HTTPS token, fetched from the trading process,
versus an always-on IB Gateway socket. Defaults to the DEMO host unless
``IRONBEAM_LIVE`` is explicitly truthy — this surface must never touch live by
accident (mirrors the Alpaca-paper / Public-paper safety stance).
"""

from __future__ import annotations

import os
from dataclasses import dataclass

DEMO_BASE_URL = "https://demo.ironbeamapi.com/v2"
LIVE_BASE_URL = "https://live.ironbeamapi.com/v2"


@dataclass(frozen=True)
class IronbeamAuth:
    username: str
    api_key: str
    account_id: str = ""
    demo: bool = True

    @property
    def base_url(self) -> str:
        return DEMO_BASE_URL if self.demo else LIVE_BASE_URL

    @classmethod
    def from_env(cls) -> IronbeamAuth:
        username = os.environ.get("IRONBEAM_USERNAME", "")
        api_key = os.environ.get("IRONBEAM_API_KEY", "")
        if not username or not api_key:
            raise ValueError("IRONBEAM_USERNAME and IRONBEAM_API_KEY env vars are required")
        # Fail-safe: DEMO unless IRONBEAM_LIVE is explicitly truthy.
        demo = os.environ.get("IRONBEAM_LIVE", "").strip().lower() not in ("1", "true", "yes")
        return cls(
            username=username,
            api_key=api_key,
            account_id=os.environ.get("IRONBEAM_ACCOUNT_ID", ""),
            demo=demo,
        )
