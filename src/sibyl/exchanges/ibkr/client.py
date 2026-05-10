"""
Interactive Brokers TWS API client.

Implements the MarketClient ABC for IBKR. Supports equities (SMART routing),
CME crypto futures, and ForecastEx prediction markets through a single
IB Gateway connection.

Requires ``ib_async`` library and a running IB Gateway or TWS instance.

Usage:
    from sibyl.exchanges.ibkr.client import IBKRClient
    from sibyl.exchanges.ibkr.auth import IBKRAuth

    auth = IBKRAuth.from_env()
    client = IBKRClient(auth=auth)
    await client.connect()

    balance = await client.get_balance_cents()
    order = await client.place_order(order)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum

from sibyl.exchanges.ibkr.auth import IBKRAuth
from sibyl.exchanges.ibkr.forecastex import ForecastExHelper
from sibyl.exchanges.ibkr.gateway import GatewayConnection
from sibyl.exchanges.ibkr.schemas import (
    IBKRContractSpec,
    equity_contract,
    forecastex_contract,
    futures_contract,
    parse_contract_details,
    parse_execution,
    parse_order_status,
    parse_orderbook_data,
    parse_position_data,
    parse_ticker_data,
)
from sibyl.markets.base import (
    Contract,
    ContractNotFoundError,
    Fill,
    MarketClient,
    MarketConnectionError,
    MarketData,
    Order,
    OrderBook,
    OrderStatus,
    Position,
    Side,
)
from sibyl.markets.futures_registry import FuturesContractRegistry

logger = logging.getLogger(__name__)


class IBKRProductType(StrEnum):
    """IBKR product routing categories."""

    EQUITY = "equity"
    FUTURES = "futures"
    FORECASTEX = "forecastex"


@dataclass
class IBKRClientConfig:
    """Configuration for the IBKR client."""

    default_product: IBKRProductType = IBKRProductType.EQUITY
    max_reconnect_attempts: int = 5
    reconnect_delay_seconds: float = 5.0


class IBKRClient(MarketClient):
    """IBKR TWS API client implementing the MarketClient interface.

    Supports three product types through a single Gateway connection:
      - Equities: SMART-routed US stocks (zero commission via Lite, or Pro pricing)
      - CME Futures: Micro BTC/ETH futures (MBT, MET)
      - ForecastEx: Prediction market contracts (BUY-only, 3.83% APY)

    Product type is inferred from the contract_id format or can be
    set explicitly via config.default_product.
    """

    def __init__(
        self,
        auth: IBKRAuth,
        config: IBKRClientConfig | None = None,
        futures_registry: FuturesContractRegistry | None = None,
    ):
        self._auth = auth
        self._config = config or IBKRClientConfig()
        self._gateway = GatewayConnection(
            auth,
            max_reconnect_attempts=self._config.max_reconnect_attempts,
            reconnect_delay_seconds=self._config.reconnect_delay_seconds,
        )
        self._forecastex = ForecastExHelper()
        self._order_strategies: dict[str, str] = {}
        # Sibyl order_id → IBKR orderId string mapping
        self._sibyl_to_ibkr: dict[str, str] = {}

        # Contract spec cache: contract_id → IBKRContractSpec
        self._contract_cache: dict[str, IBKRContractSpec] = {}

        # Item 5.8: Decision price cache — last known mid per contract
        self._decision_prices: dict[str, int] = {}

        # Phase 1 (futures expansion ADR-003): registry used to look up the
        # multiplier per family root when constructing Position objects from
        # FUT-secType IBKR positions. Defaults to a fresh instance loaded
        # from configs/futures_specs.json — operators inject a custom one
        # for testing or alternate spec sources.
        self._futures_registry: FuturesContractRegistry | None = None
        try:
            self._futures_registry = futures_registry or FuturesContractRegistry()
        except FileNotFoundError:
            logger.warning(
                "FuturesContractRegistry not found; futures position multipliers "
                "will default to 1 — only safe for accounts with no futures"
            )

        logger.info(
            "IBKRClient initialized (default_product=%s, paper=%s, futures_registry=%s)",
            self._config.default_product,
            auth.paper,
            "loaded" if self._futures_registry else "missing",
        )

    async def connect(self) -> None:
        """Connect to IB Gateway/TWS."""
        await self._gateway.connect()

    async def close(self) -> None:
        """Disconnect from IB Gateway/TWS."""
        await self._gateway.disconnect()

    @property
    def forecastex(self) -> ForecastExHelper:
        """Access ForecastEx-specific helpers."""
        return self._forecastex

    # -------------------------------------------------------------------
    # Product type inference
    # -------------------------------------------------------------------

    def _infer_product(self, contract_id: str) -> IBKRProductType:
        """Infer product type from contract_id format.

        - "MBT*", "MET*", "*FUT*": CME futures
        - "FORECASTEX-*", "FX-*": ForecastEx prediction markets
        - Everything else: Equity (SMART routed)
        """
        cid = contract_id.upper()
        if cid.startswith(("MBT", "MET")) or "FUT" in cid:
            return IBKRProductType.FUTURES
        if cid.startswith(("FORECASTEX-", "FX-")):
            return IBKRProductType.FORECASTEX
        return IBKRProductType.EQUITY

    def _is_forecastex(self, contract_id: str) -> bool:
        return self._infer_product(contract_id) == IBKRProductType.FORECASTEX

    def _build_contract_spec(self, contract_id: str) -> IBKRContractSpec:
        """Build an IBKRContractSpec for a given contract ID."""
        if contract_id in self._contract_cache:
            return self._contract_cache[contract_id]

        product = self._infer_product(contract_id)

        if product == IBKRProductType.FORECASTEX:
            # Strip prefix for ForecastEx
            symbol = contract_id
            for prefix in ("FORECASTEX-", "FX-"):
                if contract_id.upper().startswith(prefix):
                    symbol = contract_id[len(prefix) :]
                    break
            spec = forecastex_contract(symbol)
        elif product == IBKRProductType.FUTURES:
            spec = futures_contract(contract_id, expiry="", exchange="CME")
        else:
            spec = equity_contract(contract_id)

        self._contract_cache[contract_id] = spec
        return spec

    # -------------------------------------------------------------------
    # ib_async contract conversion (requires connection)
    # -------------------------------------------------------------------

    def _to_ib_contract(self, spec: IBKRContractSpec) -> object:
        """Convert IBKRContractSpec to an ib_async.Contract.

        Requires ib_async to be importable.
        """
        try:
            from ib_async import Contract as IBContract
        except ImportError as e:
            raise MarketConnectionError(
                "ib_async not installed. Install with: pip install ib_async"
            ) from e

        contract = IBContract()
        contract.symbol = spec.symbol
        contract.secType = spec.sec_type
        contract.exchange = spec.exchange
        contract.currency = spec.currency
        if spec.last_trade_date:
            contract.lastTradeDateOrContractMonth = spec.last_trade_date
        if spec.multiplier:
            contract.multiplier = spec.multiplier
        return contract

    # -------------------------------------------------------------------
    # MarketClient ABC — Orders
    # -------------------------------------------------------------------

    async def place_order(self, order: Order) -> Order:
        """Submit a limit order via IBKR.

        For ForecastEx: transparently converts sells into buy-opposing.
        Captures decision price (mid at order time) for IS tracking (Item 5.8).
        """
        await self._gateway.ensure_connected()
        self._order_strategies[order.order_id] = order.strategy

        # Item 5.8: Decision price tracking moved to LiveTrader signal metadata.
        # Order dataclass has no metadata field — removed to prevent AttributeError.

        side = order.side
        contract_id = order.contract_id

        # ForecastEx BUY-only conversion
        if self._is_forecastex(contract_id):
            side, contract_id = self._forecastex.resolve_exit(side, contract_id)

        spec = self._build_contract_spec(contract_id)
        ib_contract = self._to_ib_contract(spec)

        try:
            from ib_async import LimitOrder
        except ImportError as e:
            raise MarketConnectionError("ib_async not installed") from e

        action = "BUY" if side in (Side.BUY, Side.YES) else "SELL"
        is_fx = self._is_forecastex(order.contract_id)
        from sibyl.exchanges.ibkr.schemas import (
            _cents_to_dollars,
            _cents_to_forecastex,
        )

        price = (
            _cents_to_forecastex(order.price_cents)
            if is_fx
            else _cents_to_dollars(order.price_cents)
        )

        ib_order = LimitOrder(action, order.quantity, price)

        ib = self._gateway.ib
        trade = ib.placeOrder(ib_contract, ib_order)  # type: ignore[attr-defined]

        # Store Sibyl→IBKR ID mapping for cancel/get_order
        ibkr_oid = str(getattr(trade, "order", ib_order).orderId)
        self._sibyl_to_ibkr[order.order_id] = ibkr_oid

        return Order(
            order_id=order.order_id,
            contract_id=order.contract_id,
            side=order.side,
            price_cents=order.price_cents,
            quantity=order.quantity,
            status=OrderStatus.PENDING,
            strategy=order.strategy,
            exchange_order_id=str(getattr(trade, "order", ib_order).orderId),
        )

    async def cancel_order(self, order_id: str) -> Order:
        """Cancel an open order on IBKR."""
        await self._gateway.ensure_connected()
        ib = self._gateway.ib

        # Find the trade by order ID
        open_trades = ib.openTrades()  # type: ignore[attr-defined]
        # Match by either Sibyl order_id or IBKR orderId
        ibkr_id = self._sibyl_to_ibkr.get(order_id, order_id)
        for trade in open_trades:
            if str(trade.order.orderId) == ibkr_id or str(trade.order.orderId) == order_id:
                ib.cancelOrder(trade.order)  # type: ignore[attr-defined]
                from sibyl.exchanges.ibkr.schemas import (
                    _dollars_to_cents,
                    _forecastex_to_cents,
                )

                contract_id = str(getattr(trade.contract, "symbol", ""))
                is_fx = self._is_forecastex(contract_id)
                side = Side.BUY if trade.order.action == "BUY" else Side.SELL
                price_cents = (
                    _forecastex_to_cents(trade.order.lmtPrice)
                    if is_fx
                    else _dollars_to_cents(trade.order.lmtPrice)
                )
                return Order(
                    order_id=order_id,
                    contract_id=contract_id,
                    side=side,
                    price_cents=max(1, price_cents),
                    quantity=max(1, int(abs(trade.order.totalQuantity))),
                    status=OrderStatus.CANCELLED,
                    exchange_order_id=str(trade.order.orderId),
                )

        raise ContractNotFoundError(f"Order {order_id} not found in open trades")

    async def get_order(self, order_id: str) -> Order:
        """Get current state of an order."""
        await self._gateway.ensure_connected()
        ib = self._gateway.ib

        open_trades = ib.openTrades()  # type: ignore[attr-defined]
        ibkr_id = self._sibyl_to_ibkr.get(order_id, order_id)
        for trade in open_trades:
            if str(trade.order.orderId) == ibkr_id or str(trade.order.orderId) == order_id:
                os = trade.orderStatus
                contract_id = str(trade.contract.symbol)
                is_fx = self._is_forecastex(contract_id)
                return parse_order_status(
                    order_id=order_id,
                    status_str=os.status,
                    filled=os.filled,
                    remaining=os.remaining,
                    avg_fill_price=os.avgFillPrice,
                    contract_id=contract_id,
                    side_str=trade.order.action,
                    limit_price=trade.order.lmtPrice,
                    is_forecastex=is_fx,
                )

        raise ContractNotFoundError(f"Order {order_id} not found")

    # -------------------------------------------------------------------
    # MarketClient ABC — Account
    # -------------------------------------------------------------------

    async def get_positions(self) -> list[Position]:
        """Get all open positions across all product types.

        For FUT-typed positions, looks up the family multiplier from
        ``FuturesContractRegistry`` so the resulting ``Position.multiplier``
        is non-trivial. Without this, P&L for an ES position would be
        50× too small (the bug the Phase 0 hotfix exists to prevent
        as soon as a multiplier landed in any code path).
        """
        await self._gateway.ensure_connected()
        ib = self._gateway.ib

        positions = ib.positions()  # type: ignore[attr-defined]
        result = []
        for pos in positions:
            contract_id = pos.contract.symbol
            sec_type = getattr(pos.contract, "secType", "")
            exchange = getattr(pos.contract, "exchange", "")
            # Accept either spelling — see _sectype_to_domain_assetclass.
            is_fx = exchange in ("FORECASTX", "FORECASTEX")
            multiplier = self._lookup_position_multiplier(pos)
            result.append(
                parse_position_data(
                    contract_id=contract_id,
                    position=pos.position,
                    avg_cost=pos.avgCost,
                    is_forecastex=is_fx,
                    multiplier=multiplier,
                    sec_type=sec_type,
                    exchange=exchange,
                )
            )
        return result

    def _lookup_position_multiplier(self, ib_position) -> int:  # type: ignore[no-untyped-def]
        """Resolve the contract multiplier for a single IBKR position.

        * STK (equity) → 1
        * OPT on FORECASTX (ForecastEx prediction-market) → 1
          (price already in cents via :func:`_forecastex_to_cents`)
        * OPT on any other venue (single-name + index options) → **100**.
          Standard listed-option multiplier — 1 contract = 100 shares of
          underlying. Returning 1 here would silently 100x-understate
          option P&L the moment IBKR options writes into the ledger.
          (Stream 5, G7 fix.)
        * FUT → family ``multiplier_cents`` from FuturesContractRegistry,
          1 with a warning if the root is unknown.
        * Anything else → 1 (defensive default).
        """
        sec_type = getattr(ib_position.contract, "secType", "")
        exchange = getattr(ib_position.contract, "exchange", "")

        if sec_type == "OPT":
            # ForecastEx options price natively in 0..1 dollars; converted
            # to 1..99 cents by _forecastex_to_cents — multiplier stays 1.
            if exchange in ("FORECASTX", "FORECASTEX"):
                return 1
            root = getattr(ib_position.contract, "symbol", "")
            if not root:
                logger.warning(
                    "IBKR OPT position with empty symbol — multiplier=100 "
                    "applied (standard listed-option contract size). Verify "
                    "this is a US-listed option, not an exotic with a "
                    "non-100 multiplier."
                )
            return 100

        if sec_type != "FUT":
            return 1
        if self._futures_registry is None:
            return 1
        root = getattr(ib_position.contract, "symbol", "")
        try:
            family = self._futures_registry.family(root)
        except KeyError:
            logger.warning(
                "IBKR FUT position with unrecognized root %r — multiplier "
                "defaulted to 1; P&L on this contract will be incorrect. "
                "Add the family to configs/futures_specs.json.",
                root,
            )
            return 1
        return family.multiplier_cents

    async def get_balance_cents(self) -> int:
        """Get total account value in cents."""
        await self._gateway.ensure_connected()
        ib = self._gateway.ib

        account_values = ib.accountSummary()  # type: ignore[attr-defined]
        for av in account_values:
            if av.tag == "NetLiquidation" and av.currency == "USD":
                return round(float(av.value) * 100)

        # Fallback: read from accountValues
        return 0

    # -------------------------------------------------------------------
    # MarketClient ABC — Market data
    # -------------------------------------------------------------------

    async def get_orderbook(self, contract_id: str) -> OrderBook:
        """Get market depth for a contract."""
        await self._gateway.ensure_connected()
        ib = self._gateway.ib

        spec = self._build_contract_spec(contract_id)
        ib_contract = self._to_ib_contract(spec)

        # Request market depth
        tickers = await ib.reqTickersAsync(ib_contract)  # type: ignore[attr-defined]
        if not tickers:
            return OrderBook(contract_id=contract_id)

        ticker = tickers[0]
        bids = [(ticker.bid, ticker.bidSize)] if ticker.bid > 0 else []
        asks = [(ticker.ask, ticker.askSize)] if ticker.ask > 0 else []

        return parse_orderbook_data(
            contract_id=contract_id,
            bids=bids,
            asks=asks,
            is_forecastex=self._is_forecastex(contract_id),
        )

    async def get_market_data(self, contract_id: str) -> MarketData:
        """Get ticker snapshot for a contract."""
        await self._gateway.ensure_connected()
        ib = self._gateway.ib

        spec = self._build_contract_spec(contract_id)
        ib_contract = self._to_ib_contract(spec)

        tickers = await ib.reqTickersAsync(ib_contract)  # type: ignore[attr-defined]
        if not tickers:
            raise ContractNotFoundError(f"No data for {contract_id}")

        t = tickers[0]

        # Item 5.8: Cache mid price as decision price for IS tracking
        bid = t.bid if t.bid > 0 else 0
        ask = t.ask if t.ask > 0 else 0
        if bid > 0 and ask > 0:
            from sibyl.exchanges.ibkr.schemas import _dollars_to_cents, _forecastex_to_cents

            if self._is_forecastex(contract_id):
                mid_cents = _forecastex_to_cents((bid + ask) / 2)
            else:
                mid_cents = _dollars_to_cents((bid + ask) / 2)
            self._decision_prices[contract_id] = mid_cents

        return parse_ticker_data(
            contract_id=contract_id,
            bid=bid,
            ask=ask,
            last=t.last if t.last > 0 else 0,
            volume=int(t.volume) if t.volume > 0 else 0,
            is_forecastex=self._is_forecastex(contract_id),
        )

    async def get_contract(self, contract_id: str) -> Contract:
        """Get contract details from IBKR."""
        await self._gateway.ensure_connected()
        ib = self._gateway.ib

        spec = self._build_contract_spec(contract_id)
        ib_contract = self._to_ib_contract(spec)

        details_list = await ib.reqContractDetailsAsync(ib_contract)  # type: ignore[attr-defined]
        if not details_list:
            raise ContractNotFoundError(f"Contract {contract_id} not found on IBKR")

        d = details_list[0]
        return parse_contract_details(
            con_id=d.contract.conId,
            symbol=d.contract.symbol,
            sec_type=d.contract.secType,
            exchange=d.contract.exchange,
            long_name=d.longName,
            expiry=getattr(d.contract, "lastTradeDateOrContractMonth", ""),
        )

    # -------------------------------------------------------------------
    # MarketClient ABC — Fills
    # -------------------------------------------------------------------

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        """Get execution reports."""
        await self._gateway.ensure_connected()
        ib = self._gateway.ib

        executions = ib.executions()  # type: ignore[attr-defined]
        fills = []
        for execution in executions:
            if order_id and str(execution.execution.orderId) != order_id:
                continue
            contract_id = execution.contract.symbol
            fills.append(
                parse_execution(
                    exec_id=execution.execution.execId,
                    order_id=str(execution.execution.orderId),
                    contract_id=contract_id,
                    side_str=execution.execution.side,
                    price=execution.execution.price,
                    shares=execution.execution.shares,
                    commission=getattr(execution, "commissionReport", None)
                    and execution.commissionReport.commission
                    or 0.0,
                    exec_time=execution.execution.time.timestamp()
                    if hasattr(execution.execution.time, "timestamp")
                    else 0,
                    is_forecastex=self._is_forecastex(contract_id),
                )
            )
        return fills

    async def cancel_all_orders(self, contract_id: str | None = None) -> int:
        """Cancel all open orders."""
        await self._gateway.ensure_connected()
        ib = self._gateway.ib

        ib.reqGlobalCancel()  # type: ignore[attr-defined]
        return 0  # IBKR global cancel doesn't return count

    # -------------------------------------------------------------------
    # FuturesMarketClient + LeveragedMarketClient Protocols
    # (Phase 1 chunk D.4c of futures expansion, ADR-003)
    #
    # The methods below make IBKRClient structurally satisfy the
    # FuturesMarketClient Protocol (which extends LeveragedMarketClient).
    # Account-summary and margin-requirement queries are real
    # implementations that read from IBKR's account-data stream; settlement
    # price and active-contract enumeration are documented stubs awaiting
    # ib_async historical-data API integration.
    # -------------------------------------------------------------------

    async def get_account_summary(self):  # noqa: ANN201 — Protocol-conformant
        """Snapshot of broker-reported account state (Protocol implementation).

        Reads NetLiquidation, AvailableFunds, InitMarginReq, MaintMarginReq,
        UnrealizedPnL, RealizedPnL via the IBKR account summary stream.
        Tags missing from the response default to 0 — common in paper mode
        where some metrics are not populated.
        """
        from sibyl.markets.base import AccountSummary

        await self._gateway.ensure_connected()
        ib = self._gateway.ib

        tags = {
            "NetLiquidation": 0,
            "AvailableFunds": 0,
            "InitMarginReq": 0,
            "MaintMarginReq": 0,
            "UnrealizedPnL": 0,
            "RealizedPnL": 0,
        }
        for av in ib.accountSummary():  # type: ignore[attr-defined]
            if av.tag in tags and av.currency in ("USD", ""):
                try:
                    tags[av.tag] = round(float(av.value) * 100)
                except (ValueError, TypeError):
                    pass

        return AccountSummary(
            total_equity_cents=tags["NetLiquidation"],
            available_cents=tags["AvailableFunds"],
            initial_margin_used_cents=tags["InitMarginReq"],
            maintenance_margin_used_cents=tags["MaintMarginReq"],
            open_pnl_cents=tags["UnrealizedPnL"],
            realized_pnl_today_cents=tags["RealizedPnL"],
        )

    async def get_margin_requirements(self, instrument, quantity: int) -> int:
        """Return initial margin requirement in cents for the proposed position.

        Defers to the static config in ``configs/futures_margins.json``
        via the FuturesContractRegistry. A live broker query
        (ib.whatIfOrderAsync(...)) gives a more authoritative number for
        SPAN-cleared / portfolio-margined accounts; for the v1 Reg-T-style
        retail path the static config matches IBKR's published margins
        within a percent or two.
        """
        from sibyl.markets.instruments import FutureInstrument

        if not isinstance(instrument, FutureInstrument):
            return 0
        if self._futures_registry is None:
            return 0
        try:
            family = self._futures_registry.family(instrument.root)
        except KeyError:
            return 0
        # multiplier_cents on the family is the per-contract dollar P&L per
        # cent of price — we don't need it here. Margin numbers live in
        # configs/futures_margins.json which MarginManager loads. For this
        # Protocol method, defer to the *registry*'s view; the canonical
        # per-position margin is computed by MarginManager.requirement().
        # Returning the family-level initial margin × quantity is the right
        # answer for a preflight check.
        from sibyl.risk.margin_manager import MarginManager

        mm = MarginManager()  # loads margins config
        if not mm.has_margin_for(family.root):
            return 0
        return mm._initial[family.root] * abs(quantity)

    async def set_leverage(self, instrument, leverage: int) -> None:
        """No-op for IBKR futures.

        IBKR does not expose a per-instrument leverage setter — leverage is
        determined by the margin posted at the account level and the
        SPAN/Reg-T schedule for the family. The method exists to satisfy
        the LeveragedMarketClient Protocol so PerpetualMarketClient
        implementations (Bybit, Phase 2b) can share the surface without
        per-venue conditionals at call sites.
        """
        return None

    async def get_settlement_price(self, instrument, settlement_date):
        """Return the official daily settlement price in cents for a futures contract.

        Issues a single-bar historical-data request to IBKR's data feed.
        CME publishes the official settle ~15 minutes after RTH close;
        IBKR's ``reqHistoricalDataAsync`` with ``whatToShow='SETTLEMENT'``
        returns it once available. The bar's ``close`` field is the settle.

        Returns None when:
          * The instrument isn't a FutureInstrument (only futures have
            settle prices in this Protocol's contract).
          * The IBKR data request times out, returns no bars, or raises.
            None is the documented "settlement not yet published" signal
            that MarkToMarketSettler interprets as "skip this position";
            this graceful degradation is preferable to crashing the
            settler and the trader's poll loop.
        """
        from sibyl.markets.instruments import FutureInstrument

        if not isinstance(instrument, FutureInstrument):
            return None

        await self._gateway.ensure_connected()
        ib = self._gateway.ib

        try:
            ib_contract = self._futures_instrument_to_ib_contract(instrument)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Settlement price: failed to build IB contract for %s%s: %s",
                instrument.root,
                instrument.contract_month,
                exc,
            )
            return None

        end_dt = f"{settlement_date.strftime('%Y%m%d')} 23:59:59"
        try:
            bars = await ib.reqHistoricalDataAsync(  # type: ignore[attr-defined]
                ib_contract,
                endDateTime=end_dt,
                durationStr="1 D",
                barSizeSetting="1 day",
                whatToShow="SETTLEMENT",
                useRTH=True,
                formatDate=1,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Settlement price: reqHistoricalDataAsync failed for %s%s on %s: %s",
                instrument.root,
                instrument.contract_month,
                settlement_date.isoformat(),
                exc,
            )
            return None

        if not bars:
            return None
        latest = bars[-1]
        try:
            return round(float(latest.close) * 100)
        except (TypeError, ValueError, AttributeError):
            return None

    async def get_active_contracts(self, root: str):
        """Enumerate active futures contracts for a family root.

        Issues ``reqContractDetailsAsync`` against a partial Future contract
        (symbol + secType only) to enumerate every contract IBKR will route
        for that root. Returns FutureInstrument objects ordered by
        last-trading-day ascending. Empty list on any failure.

        Falls back to the registry's view (front + 2 back months) when the
        live broker query times out, returns nothing, or raises. The
        registry view is correct for normal H/M/U/Z cycles but may miss
        thinly-listed back contracts or ICE products with non-standard
        schedules — preferring live data when available.
        """
        from datetime import date as _date

        if self._futures_registry is None:
            return []

        # Live broker query — preferred path
        live_contracts = await self._fetch_live_active_contracts(root)
        if live_contracts:
            return live_contracts

        # Registry fallback — front + 2 back months
        try:
            today = _date.today()
            return [
                self._futures_registry.front_month(root, as_of=today),
                self._futures_registry.back_month(root, as_of=today, n=1),
                self._futures_registry.back_month(root, as_of=today, n=2),
            ]
        except (KeyError, RuntimeError):
            return []

    # -------------------------------------------------------------------
    # Options chain + Greeks (Phase 8 / ADR-004 fan-out)
    # -------------------------------------------------------------------

    async def get_option_chain(
        self,
        underlying: str,
        *,
        expiry_filter: str | None = None,
    ):
        """Enumerate listed expirations + strikes for an equity underlying."""
        from sibyl.exchanges.ibkr.options import get_option_chain as _chain

        await self._gateway.ensure_connected()
        return await _chain(self._gateway.ib, underlying, expiry_filter=expiry_filter)

    async def get_option_greeks_snapshot(
        self,
        underlying: str,
        expiry: str,
        strike: float,
        right: str,
        *,
        timeout: float = 8.0,
    ):
        """One-shot Greeks snapshot for a single option."""
        from sibyl.exchanges.ibkr.options import get_option_greeks_snapshot as _snap

        await self._gateway.ensure_connected()
        return await _snap(
            self._gateway.ib,
            underlying,
            expiry,
            strike,
            right,
            timeout=timeout,
        )

    async def subscribe_option_greeks(
        self,
        underlying: str,
        expiry: str,
        strike: float,
        right: str,
        callback,
    ):
        """Stream Greeks for an option contract. Caller MUST unsubscribe."""
        from sibyl.exchanges.ibkr.options import subscribe_option_greeks as _sub

        await self._gateway.ensure_connected()
        return await _sub(
            self._gateway.ib,
            underlying,
            expiry,
            strike,
            right,
            callback,
        )

    # -------------------------------------------------------------------
    # Live IBKR queries for futures contracts (PR #5 transplant)
    # -------------------------------------------------------------------

    async def _fetch_live_active_contracts(self, root: str):
        """Live IBKR query for active contracts in a family. Returns [] on failure."""
        if self._futures_registry is None:
            return []
        try:
            family = self._futures_registry.family(root)
        except KeyError:
            return []

        await self._gateway.ensure_connected()
        ib = self._gateway.ib

        try:
            from ib_async import Contract as IBContract
        except ImportError:
            return []

        partial = IBContract()
        partial.symbol = root
        partial.secType = "FUT"
        partial.exchange = self._ib_exchange_name(family.exchange.value)

        try:
            details_list = await ib.reqContractDetailsAsync(partial)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Live active contracts: query failed for %s: %s", root, exc)
            return []

        if not details_list:
            return []

        contracts = []
        for detail in details_list:
            try:
                inst = self._parse_active_contract(detail.contract, family)
                if inst is not None:
                    contracts.append(inst)
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Skipping IBKR contract detail for %s (parse failed: %s)",
                    root,
                    exc,
                )
                continue

        return sorted(contracts, key=lambda c: c.expiry_date)

    def _futures_instrument_to_ib_contract(self, instrument):
        """Build an ib_async Future Contract from a FutureInstrument."""
        from ib_async import Contract as IBContract

        contract = IBContract()
        contract.symbol = instrument.root
        contract.secType = "FUT"
        contract.exchange = self._ib_exchange_name(instrument.exchange.value)
        contract.lastTradeDateOrContractMonth = instrument.expiry_date.strftime("%Y%m%d")
        contract.currency = instrument.quote_currency.value
        return contract

    @staticmethod
    def _ib_exchange_name(exchange_id: str) -> str:
        """Map our Exchange enum's lowercase string to IBKR's exchange name."""
        # IBKR uses uppercase exchange identifiers. Most map 1:1; a couple
        # of CME-Group umbrella codes need explicit mapping.
        mapping = {
            "cme": "CME",
            "cbot": "CBOT",
            "nymex": "NYMEX",
            "comex": "COMEX",
            "ice": "ICE",
            "globex": "GLOBEX",
            "cfe": "CFE",
        }
        return mapping.get(exchange_id, exchange_id.upper())

    def _parse_active_contract(self, ib_contract, family):
        """Parse an ib_async Contract row into a FutureInstrument."""
        from datetime import date as _date

        from sibyl.markets.instruments import FutureInstrument

        expiry_str = getattr(ib_contract, "lastTradeDateOrContractMonth", "")
        if not expiry_str:
            return None
        try:
            if len(expiry_str) == 8:
                expiry = _date(int(expiry_str[:4]), int(expiry_str[4:6]), int(expiry_str[6:8]))
            elif len(expiry_str) == 6:
                # Month-only — last trading day defaults to 1st-of-month placeholder;
                # the registry has the real expiry rule.
                expiry = _date(int(expiry_str[:4]), int(expiry_str[4:6]), 1)
            else:
                return None
        except ValueError:
            return None

        # Construct contract_month code from the expiry month
        from sibyl.markets.futures_registry import MONTH_TO_CODE

        month_code = MONTH_TO_CODE.get(expiry.month)
        if month_code is None:
            return None
        contract_month = f"{month_code}{expiry.year % 100:02d}"

        return FutureInstrument(
            root=family.root,
            contract_month=contract_month,
            underlying=family.underlying,
            exchange=family.exchange,
            expiry_date=expiry,
            multiplier_cents=family.multiplier_cents,
            tick_size_cents=family.tick_size_cents,
            point_value_cents=family.point_value_cents,
            settlement_type=family.settlement_type,
            quote_currency=family.quote_currency,
            margin_currency=family.margin_currency,
            trading_hours=family.trading_hours,
        )
