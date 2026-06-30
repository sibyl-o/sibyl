"""IronbeamClient — a ``MarketClient`` over the Ironbeam REST v2 API.

Daemon-free futures execution: a stateless Bearer token (no IB Gateway), reached
over plain HTTPS. Implements the nine ``MarketClient`` methods plus the
``FuturesMarketClient`` Protocol surface (margin/account/settlement/active
contracts) so ``isinstance(client, FuturesMarketClient)`` holds.

Scope: ORDER EXECUTION + POSITIONS/ACCOUNT for the futures overlay. Ironbeam has
no historical-bars endpoint, so the TSMOM 12-month signal stays on Sibyl's
yfinance continuous-parquet (``series_source="parquet"``) — this client never
serves the signal, only the broker side. ``get_settlement_price`` returns None
(Ironbeam publishes no settlement bar); the MTM settler already falls back
(ADR-003 #1018).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date

import httpx

from sibyl.exchanges.ironbeam.auth import IronbeamAuth
from sibyl.exchanges.ironbeam.schemas import (
    balance_cents_from,
    order_to_body,
    parse_fill,
    parse_order,
    parse_position,
    parse_quote,
    to_ironbeam_symbol,
)
from sibyl.markets.base import (
    AccountSummary,
    Contract,
    ContractType,
    Fill,
    MarketClient,
    MarketData,
    Order,
    OrderBook,
    OrderBookLevel,
    OrderStatus,
    Position,
    Side,
)

logger = logging.getLogger(__name__)


class IronbeamClient(MarketClient):
    """Async REST client for the Ironbeam futures API."""

    def __init__(
        self,
        auth: IronbeamAuth,
        futures_registry: object | None = None,
        *,
        timeout_seconds: float = 15.0,
    ) -> None:
        self._auth = auth
        self._timeout = timeout_seconds
        self._http: httpx.AsyncClient | None = None
        self._token: str | None = None
        self._lock = asyncio.Lock()
        if futures_registry is None:
            try:
                from sibyl.markets.futures_registry import FuturesContractRegistry

                futures_registry = FuturesContractRegistry()
            except Exception:  # noqa: BLE001 — multiplier defaults to 1 without it
                futures_registry = None
        self._registry = futures_registry

    # ── transport ──────────────────────────────────────────────────────────
    async def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            async with self._lock:
                if self._http is None:
                    self._http = httpx.AsyncClient(
                        base_url=self._auth.base_url, timeout=httpx.Timeout(self._timeout)
                    )
        return self._http

    async def _authenticate(self) -> str:
        http = await self._client()
        resp = await http.post(
            "/auth", json={"username": self._auth.username, "apiKey": self._auth.api_key}
        )
        resp.raise_for_status()
        data = resp.json()
        token = data.get("token") or data.get("accessToken") or ""
        if not token:
            raise RuntimeError(f"Ironbeam /auth returned no token: {data}")
        self._token = token
        return token

    async def _request(self, method: str, path: str, **kw) -> dict:
        http = await self._client()
        if self._token is None:
            await self._authenticate()
        headers = {"Authorization": f"Bearer {self._token}"}
        resp = await http.request(method, path, headers=headers, **kw)
        if resp.status_code == 401:  # token expired → re-auth once
            await self._authenticate()
            headers = {"Authorization": f"Bearer {self._token}"}
            resp = await http.request(method, path, headers=headers, **kw)
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    @property
    def _account_id(self) -> str:
        if not self._auth.account_id:
            raise RuntimeError("IRONBEAM_ACCOUNT_ID is required for account/order calls")
        return self._auth.account_id

    def _multiplier_for(self, contract_id: str) -> int:
        if self._registry is None:
            return 1
        import re

        m = re.match(r"^([A-Z0-9]+?)[FGHJKMNQUVXZ]\d{2}$", contract_id.upper())
        if m is None:
            return 1
        try:
            return int(self._registry.family(m.group(1)).multiplier_cents)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            return 1

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    # ── MarketClient: orders ─────────────────────────────────────────────────
    async def place_order(self, order: Order) -> Order:
        data = await self._request(
            "POST", f"/order/{self._account_id}/place", json=order_to_body(order, self._account_id)
        )
        return parse_order(data, fallback=order)

    async def cancel_order(self, order_id: str) -> Order:
        await self._request("DELETE", f"/order/{order_id}")
        try:
            return await self.get_order(order_id)
        except httpx.HTTPError:
            return Order(
                order_id=order_id,
                contract_id="",
                side=Side.BUY,
                price_cents=1,
                quantity=1,
                status=OrderStatus.CANCELLED,
            )

    async def get_order(self, order_id: str) -> Order:
        data = await self._request("GET", f"/order/{order_id}")
        return parse_order(data)

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        path = f"/order/{order_id}/fills" if order_id else f"/account/{self._account_id}/fills"
        data = await self._request("GET", path)
        rows = data.get("fills", data.get("orderFills", [])) if isinstance(data, dict) else []
        return [parse_fill(r) for r in rows]

    # ── MarketClient: account ────────────────────────────────────────────────
    async def get_positions(self) -> list[Position]:
        data = await self._request("GET", f"/account/{self._account_id}/positions")
        rows = data.get("positions", []) if isinstance(data, dict) else []
        out: list[Position] = []
        for r in rows:
            sym = r.get("exchSym") or r.get("symbol") or ""
            cid = sym.split(":", 1)[1].replace(".", "") if ":" in sym else sym
            pos = parse_position(r, multiplier=self._multiplier_for(cid))
            if pos is not None:
                out.append(pos)
        return out

    async def get_balance_cents(self) -> int:
        data = await self._request(
            "GET", f"/account/{self._account_id}/balance", params={"balanceType": "CURRENT_OPEN"}
        )
        return balance_cents_from(data if isinstance(data, dict) else {})

    # ── MarketClient: market data ────────────────────────────────────────────
    async def get_market_data(self, contract_id: str) -> MarketData:
        sym = to_ironbeam_symbol(contract_id)
        data = await self._request("GET", "/market/quotes", params={"symbols": sym})
        rows = data.get("quotes", []) if isinstance(data, dict) else []
        quote = rows[0] if rows else (data if isinstance(data, dict) else {})
        return parse_quote(quote, contract_id)

    async def get_orderbook(self, contract_id: str) -> OrderBook:
        md = await self.get_market_data(contract_id)
        bids = (
            [OrderBookLevel(price_cents=md.yes_bid_cents, quantity=0)] if md.yes_bid_cents else []
        )
        asks = (
            [OrderBookLevel(price_cents=md.yes_ask_cents, quantity=0)] if md.yes_ask_cents else []
        )
        return OrderBook(contract_id=contract_id, yes_bids=bids, yes_asks=asks)

    async def get_contract(self, contract_id: str) -> Contract:
        return Contract(
            contract_id=contract_id,
            event_id=contract_id,
            title=contract_id,
            contract_type=ContractType.FUTURES,
            domain="futures",
            asset_class="future",
        )

    # ── FuturesMarketClient Protocol ─────────────────────────────────────────
    async def get_account_summary(self) -> AccountSummary:
        bal = await self._request(
            "GET", f"/account/{self._account_id}/balance", params={"balanceType": "CURRENT_OPEN"}
        )
        bal = bal if isinstance(bal, dict) else {}
        from sibyl.exchanges.ironbeam.schemas import _dollars_to_cents

        return AccountSummary(
            total_equity_cents=balance_cents_from(bal),
            available_cents=_dollars_to_cents(bal.get("availableFunds", bal.get("cashBalance", 0))),
            initial_margin_used_cents=_dollars_to_cents(bal.get("initialMargin", 0)),
            maintenance_margin_used_cents=_dollars_to_cents(bal.get("maintenanceMargin", 0)),
            open_pnl_cents=_dollars_to_cents(bal.get("openTradeEquity", 0)),
            realized_pnl_today_cents=_dollars_to_cents(bal.get("realizedPnl", 0)),
        )

    async def get_margin_requirements(self, instrument: object, quantity: int) -> int:
        """Initial margin (cents) for the proposed position, from the broker's
        risk endpoint when available; 0 (unknown) on miss — the MarginManager
        treats 0 conservatively rather than fabricating a number."""
        try:
            data = await self._request("GET", f"/account/{self._account_id}/risk")
        except httpx.HTTPError:
            return 0
        from sibyl.exchanges.ironbeam.schemas import _dollars_to_cents

        per = _dollars_to_cents((data or {}).get("initialMarginPerContract", 0))
        return per * abs(quantity)

    async def set_leverage(self, instrument: object, leverage: int) -> None:
        """No-op — dated futures use exchange SPAN margin, not a settable leverage."""
        return None

    async def get_settlement_price(self, instrument: object, settlement_date: date) -> int | None:
        """Ironbeam publishes no settlement-bar endpoint → None. The MTM settler
        falls back to its other price source (ADR-003 #1018); returning None is
        the documented graceful-miss contract."""
        return None

    async def get_active_contracts(self, root: str) -> list:
        """Not served by this client — Sibyl resolves the active/front contract
        via the FuturesContractRegistry, not a broker query. Returns []."""
        return []
