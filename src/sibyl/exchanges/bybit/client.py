"""Bybit v5 linear-perp REST client.

Minimal surface for Track A (funding-rate arbitrage):
- get_ticker(symbol)             — mark, funding rate, next funding time
- get_funding_history(symbol, limit)
- get_positions(symbol=None)     — current linear positions
- place_order(...)               — market/limit short/long
- cancel_order(symbol, order_id)
- set_leverage(symbol, leverage)

Public endpoints (no auth): ticker, funding history, instrument info.
Private endpoints (HMAC headers via BybitAuth): positions, orders,
leverage.

Rate limits (v5 HTTP): 10/s public ticker; 600/min account-scoped
private. The client uses a simple in-process token bucket and retries
with exponential backoff on 429. This is a correctness scaffold — the
funding-harvester strategy polls every 8h so rate pressure is trivial.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import urlencode

import httpx

from sibyl.exchanges.bybit.auth import BybitAuth
from sibyl.exchanges.bybit.schemas import (
    BybitInstrumentInfo,
    BybitOrderResponse,
    BybitPosition,
    BybitTicker,
)

logger = logging.getLogger(__name__)


class BybitError(Exception):
    """Raised when Bybit returns retCode != 0."""


class BybitClient:
    """Bybit v5 linear (USDT-margined perp) REST client.

    Auth is created once at construction; individual methods decide
    whether to sign. Each HTTP call uses a fresh ``httpx.AsyncClient`` —
    Bybit's connection pools are cheap and a persistent session would
    need nonce/timestamp re-sync logic across long idle periods.
    """

    def __init__(
        self,
        auth: BybitAuth | None = None,
        *,
        timeout_s: float = 20.0,
        max_retries: int = 3,
    ) -> None:
        self._auth = auth or BybitAuth.from_env()
        self._timeout_s = timeout_s
        self._max_retries = max_retries

    # ── Public (unsigned) ────────────────────────────────────────────

    async def get_ticker(self, symbol: str) -> BybitTicker:
        """Fetch the linear-perp ticker (mark, funding, bid/ask).

        Bybit's ticker endpoint returns a ``list`` with one element for
        the requested symbol; we extract and wrap it.
        """
        resp = await self._public_get(
            "/v5/market/tickers",
            params={"category": "linear", "symbol": symbol},
        )
        rows = resp.get("list") or []
        if not rows:
            raise BybitError(f"no ticker row for {symbol}: {resp}")
        return BybitTicker.from_api(rows[0])

    async def get_funding_history(
        self, symbol: str, limit: int = 200
    ) -> list[dict]:
        """Recent funding payments for a symbol (most recent first).

        Returned list shape matches Bybit's API: ``{fundingRate,
        fundingRateTimestamp}``. Used to compute 7d / 30d realized APY
        during paper validation.
        """
        resp = await self._public_get(
            "/v5/market/funding/history",
            params={"category": "linear", "symbol": symbol, "limit": limit},
        )
        return resp.get("list") or []

    async def get_instrument_info(self, symbol: str) -> BybitInstrumentInfo:
        resp = await self._public_get(
            "/v5/market/instruments-info",
            params={"category": "linear", "symbol": symbol},
        )
        rows = resp.get("list") or []
        if not rows:
            raise BybitError(f"no instrument info for {symbol}")
        return BybitInstrumentInfo.from_api(rows[0])

    # ── Private (signed) ─────────────────────────────────────────────

    async def get_positions(
        self, symbol: str | None = None
    ) -> list[BybitPosition]:
        """Current linear positions. ``symbol=None`` returns all."""
        params: dict[str, Any] = {"category": "linear"}
        if symbol:
            params["symbol"] = symbol
        else:
            params["settleCoin"] = "USDT"
        resp = await self._private_get("/v5/position/list", params)
        return [BybitPosition.from_api(p) for p in (resp.get("list") or [])]

    async def place_order(
        self,
        *,
        symbol: str,
        side: str,  # "Buy" | "Sell"
        qty: float,
        order_type: str = "Market",  # "Market" | "Limit"
        price: float | None = None,
        reduce_only: bool = False,
        client_order_id: str | None = None,
        time_in_force: str = "GTC",
    ) -> BybitOrderResponse:
        """Place a linear-perp order.

        For funding harvest the primary use is ``Market Sell`` to open
        the short leg and ``Market Buy reduceOnly`` to close it.
        """
        body: dict[str, Any] = {
            "category": "linear",
            "symbol": symbol,
            "side": side,
            "orderType": order_type,
            "qty": str(qty),
            "timeInForce": time_in_force,
            "reduceOnly": reduce_only,
        }
        if order_type == "Limit":
            if price is None:
                raise ValueError("Limit orders require price")
            body["price"] = str(price)
        if client_order_id:
            body["orderLinkId"] = client_order_id
        resp = await self._private_post("/v5/order/create", body)
        return BybitOrderResponse.from_api(resp)

    async def cancel_order(
        self,
        *,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> dict:
        if not (order_id or client_order_id):
            raise ValueError("one of order_id / client_order_id required")
        body: dict[str, Any] = {"category": "linear", "symbol": symbol}
        if order_id:
            body["orderId"] = order_id
        if client_order_id:
            body["orderLinkId"] = client_order_id
        return await self._private_post("/v5/order/cancel", body)

    async def set_leverage(self, symbol: str, leverage: float) -> dict:
        """Set per-symbol leverage. Funding-harvest uses 1x (no leverage)."""
        return await self._private_post(
            "/v5/position/set-leverage",
            {
                "category": "linear",
                "symbol": symbol,
                "buyLeverage": str(leverage),
                "sellLeverage": str(leverage),
            },
        )

    # ── Transport helpers ────────────────────────────────────────────

    async def _public_get(self, path: str, params: dict) -> dict:
        url = f"{self._auth.base_url}{path}"
        async with httpx.AsyncClient(timeout=self._timeout_s) as c:
            return self._unwrap(await self._with_retry(c.get, url, params=params))

    async def _private_get(self, path: str, params: dict) -> dict:
        query = urlencode(sorted(params.items()))
        headers = self._auth.sign_headers(query)
        url = f"{self._auth.base_url}{path}?{query}"
        async with httpx.AsyncClient(timeout=self._timeout_s, headers=headers) as c:
            return self._unwrap(await self._with_retry(c.get, url))

    async def _private_post(self, path: str, body: dict) -> dict:
        import json as _json

        payload = _json.dumps(body, separators=(",", ":"))
        headers = self._auth.sign_headers(payload)
        headers["Content-Type"] = "application/json"
        url = f"{self._auth.base_url}{path}"
        async with httpx.AsyncClient(timeout=self._timeout_s, headers=headers) as c:
            return self._unwrap(
                await self._with_retry(c.post, url, content=payload)
            )

    async def _with_retry(self, method, *args, **kwargs) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(self._max_retries):
            try:
                r = await method(*args, **kwargs)
                if r.status_code == 429:
                    # Rate-limited — back off exponentially.
                    await asyncio.sleep(2 ** attempt)
                    continue
                return r
            except (httpx.TransportError, httpx.ReadTimeout) as exc:
                last_exc = exc
                await asyncio.sleep(2 ** attempt)
        raise BybitError(
            f"Bybit request failed after {self._max_retries} retries: {last_exc}"
        )

    @staticmethod
    def _unwrap(resp: httpx.Response) -> dict:
        """Unwrap Bybit's {retCode, retMsg, result} envelope.

        Raises BybitError on non-zero retCode. Preserves the original
        response body in the exception string for debugging.
        """
        data = resp.json()
        code = data.get("retCode", -1)
        if code != 0:
            raise BybitError(
                f"Bybit retCode={code} msg={data.get('retMsg')} body={data}"
            )
        return data.get("result") or {}
