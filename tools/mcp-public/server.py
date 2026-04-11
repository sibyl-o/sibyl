"""
MCP Public.com — Brokerage interface for Claude Code.

Read-only portfolio, market data, options chains/greeks, and pre-trade
preflight analysis via the official ``publicdotcom-py`` SDK.  No order
execution — use Sibyl's trading pipeline or the Public.com UI for that.

Environment variables:
    PUBLIC_API_SECRET  — API secret from https://public.com/settings/v2/api
    PUBLIC_ACCOUNT_ID  — Brokerage account ID

Usage (stdio, for Claude Code):
    uv run --directory /path/to/mcp-public python server.py
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from mcp.server.fastmcp import FastMCP
from public_api_sdk import (
    ApiKeyAuthConfig,
    AsyncPublicApiClient,
    AsyncPublicApiClientConfiguration,
    OrderInstrument,
)
from public_api_sdk.models import (
    HistoryRequest,
    InstrumentType,
    OptionChainRequest,
    OptionExpirationsRequest,
    PreflightRequest,
)
from public_api_sdk.models.order import (
    EquityMarketSession,
    OrderExpirationRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

mcp = FastMCP(
    "public",
    instructions=(
        "Public.com brokerage interface. Use these tools to check your "
        "portfolio, get real-time quotes, explore options chains with greeks, "
        "and run preflight analysis before trades. Read-only — no order "
        "execution. Covers equities, options, crypto, ETFs, and bonds."
    ),
)

# ---------------------------------------------------------------------------
# SDK singleton
# ---------------------------------------------------------------------------

_client: AsyncPublicApiClient | None = None
_client_lock = asyncio.Lock()


async def _get_client() -> AsyncPublicApiClient:
    """Lazy-init the SDK client (double-checked locking)."""
    global _client
    if _client is None:
        async with _client_lock:
            if _client is None:
                api_secret = os.environ.get("PUBLIC_API_SECRET", "")
                account_id = os.environ.get("PUBLIC_ACCOUNT_ID", "")
                if not api_secret or not account_id:
                    raise RuntimeError(
                        "PUBLIC_API_SECRET and PUBLIC_ACCOUNT_ID must be set"
                    )
                _client = AsyncPublicApiClient(
                    auth_config=ApiKeyAuthConfig(
                        api_secret_key=api_secret,
                        validity_minutes=15,
                    ),
                    config=AsyncPublicApiClientConfiguration(
                        default_account_number=account_id,
                    ),
                )
    return _client


def _dec(v: Decimal | None) -> str:
    """Format a Decimal for display (2dp for dollars)."""
    if v is None:
        return "—"
    return f"{v:.2f}"


def _pct(v: Decimal | None) -> str:
    """Format a Decimal as a percentage."""
    if v is None:
        return "—"
    return f"{v:+.2f}%"


def _infer_instrument_type(symbol: str) -> InstrumentType:
    """Infer InstrumentType from symbol format.

    Crypto symbols on Public.com use a dash (BTC-USD, ETH-USD).
    Everything else is treated as EQUITY (covers stocks, ETFs, indices).
    """
    if "-" in symbol:
        return InstrumentType.CRYPTO
    return InstrumentType.EQUITY


# =========================================================================
# Tier 1: Portfolio & Account
# =========================================================================


@mcp.tool()
async def get_portfolio() -> str:
    """
    Get all positions in your Public.com portfolio with P&L.

    Returns a formatted table of holdings: symbol, type, quantity,
    avg cost, current price, market value, gain/loss, and % of portfolio.
    """
    sdk = await _get_client()
    portfolio = await sdk.get_portfolio()

    lines = [
        f"**Account:** {portfolio.account_id} ({portfolio.account_type.value})",
        "",
    ]

    # Equity breakdown
    bp = portfolio.buying_power
    lines.append("## Buying Power")
    lines.append(f"- Cash-only: ${_dec(bp.cash_only_buying_power)}")
    lines.append(f"- Margin: ${_dec(bp.buying_power)}")
    lines.append(f"- Options: ${_dec(bp.options_buying_power)}")
    lines.append("")

    # Equity summary
    if portfolio.equity:
        lines.append("## Equity Breakdown")
        for eq in portfolio.equity:
            lines.append(f"- {eq.type.value}: ${_dec(eq.value)} ({_pct(eq.percentage_of_portfolio)})")
        lines.append("")

    # Positions
    if not portfolio.positions:
        lines.append("*No open positions.*")
    else:
        lines.append("## Positions")
        lines.append(
            "| Symbol | Type | Qty | Avg Cost | Current | Value | Gain | Gain % | Portfolio % |"
        )
        lines.append(
            "|--------|------|-----|----------|---------|-------|------|--------|-------------|"
        )
        for pos in portfolio.positions:
            sym = pos.instrument.symbol
            itype = pos.instrument.type.value
            qty = pos.quantity
            cost_per = _dec(pos.cost_basis.unit_cost) if pos.cost_basis else "—"
            current = _dec(pos.last_price.last_price) if pos.last_price else "—"
            value = _dec(pos.current_value)
            gain = _dec(pos.cost_basis.gain_value) if pos.cost_basis else "��"
            gain_pct = _pct(pos.cost_basis.gain_percentage) if pos.cost_basis else "—"
            port_pct = _pct(pos.percent_of_portfolio)

            lines.append(
                f"| {sym} | {itype} | {qty} | ${cost_per} | ${current} | ${value} | ${gain} | {gain_pct} | {port_pct} |"
            )

    return "\n".join(lines)


@mcp.tool()
async def get_balance() -> str:
    """
    Get account balance and buying power breakdown.

    Returns cash balance, equity by asset type (stocks, options, crypto,
    bonds), total portfolio value, and buying power (cash-only, margin,
    options).
    """
    sdk = await _get_client()
    portfolio = await sdk.get_portfolio()

    bp = portfolio.buying_power
    total = sum((eq.value for eq in portfolio.equity), Decimal(0))

    lines = [
        f"**Account:** {portfolio.account_id}",
        f"**Total Equity:** ${_dec(total)}",
        "",
        "## Asset Breakdown",
    ]
    for eq in portfolio.equity:
        lines.append(f"- {eq.type.value}: ${_dec(eq.value)}")

    lines.append("")
    lines.append("## Buying Power")
    lines.append(f"- Cash-only: ${_dec(bp.cash_only_buying_power)}")
    lines.append(f"- Margin: ${_dec(bp.buying_power)}")
    lines.append(f"- Options: ${_dec(bp.options_buying_power)}")

    return "\n".join(lines)


@mcp.tool()
async def get_order_status(order_id: str) -> str:
    """
    Check the status of a specific order by its ID.

    Args:
        order_id: The Public.com order UUID.

    Returns order details: status, symbol, side, type, quantity,
    limit price, fill quantity, average fill price, and timestamps.
    """
    sdk = await _get_client()
    order = await sdk.get_order(order_id)

    lines = [
        f"**Order:** {order.order_id}",
        f"**Symbol:** {order.instrument.symbol} ({order.instrument.type.value})",
        f"**Side:** {order.side.value}",
        f"**Type:** {order.type.value}",
        f"**Status:** {order.status.value}",
        f"**Quantity:** {order.quantity or '—'}",
        f"**Limit Price:** ${_dec(order.limit_price)}",
        f"**Filled:** {order.filled_quantity or 0} @ ${_dec(order.average_price)}",
        f"**Created:** {order.created_at or '—'}",
        f"**Closed:** {order.closed_at or '—'}",
    ]
    if order.reject_reason:
        lines.append(f"**Reject Reason:** {order.reject_reason}")

    return "\n".join(lines)


@mcp.tool()
async def get_open_orders() -> str:
    """
    List all open (non-terminal) orders.

    Returns a table of pending, partially filled, or otherwise active
    orders with their symbol, side, type, quantity, limit price, fill
    status, and creation time.
    """
    sdk = await _get_client()
    portfolio = await sdk.get_portfolio()

    terminal = {
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
        OrderStatus.QUEUED_CANCELLED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
        OrderStatus.REPLACED,
    }

    open_orders = [o for o in (portfolio.orders or []) if o.status not in terminal]

    if not open_orders:
        return "*No open orders.*"

    lines = [
        "## Open Orders",
        "| Symbol | Side | Type | Qty | Limit | Status | Filled | Created |",
        "|--------|------|------|-----|-------|--------|--------|---------|",
    ]
    for o in open_orders:
        lines.append(
            f"| {o.instrument.symbol} | {o.side.value} | {o.type.value} "
            f"| {o.quantity or '—'} | ${_dec(o.limit_price)} "
            f"| {o.status.value} | {o.filled_quantity or 0} "
            f"| {o.created_at or '—'} |"
        )

    return "\n".join(lines)


@mcp.tool()
async def get_fills(limit: int = 20) -> str:
    """
    Get recent filled orders from your portfolio.

    Args:
        limit: Maximum number of fills to return (default 20).

    Returns filled orders with symbol, side, quantity, average fill
    price, and close time. Commission is $0 (Public.com is commission-free).
    """
    sdk = await _get_client()
    portfolio = await sdk.get_portfolio()

    filled = [
        o
        for o in (portfolio.orders or [])
        if o.status == OrderStatus.FILLED and o.filled_quantity
    ]
    _epoch = datetime.min.replace(tzinfo=timezone.utc)
    filled.sort(key=lambda o: o.closed_at or _epoch, reverse=True)
    filled = filled[:limit]

    if not filled:
        return "*No recent fills.*"

    lines = [
        "## Recent Fills",
        "| Symbol | Side | Qty | Avg Price | Total | Closed |",
        "|--------|------|-----|-----------|-------|--------|",
    ]
    for o in filled:
        total = (o.filled_quantity or 0) * (o.average_price or 0)
        lines.append(
            f"| {o.instrument.symbol} | {o.side.value} "
            f"| {o.filled_quantity} | ${_dec(o.average_price)} "
            f"| ${_dec(total)} | {o.closed_at or '—'} |"
        )

    return "\n".join(lines)


@mcp.tool()
async def get_history(days_back: int = 30) -> str:
    """
    Get account transaction history (trades, deposits, dividends, etc.).

    Args:
        days_back: Number of days of history to fetch (default 30, max 365).

    Returns a table of transactions: date, type, symbol, side,
    quantity, net amount, and description.
    """
    sdk = await _get_client()

    days_back = min(max(days_back, 1), 365)
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days_back)

    request = HistoryRequest(start=start, end=end, page_size=50)
    page = await sdk.get_history(request)

    if not page.transactions:
        return f"*No transactions in the last {days_back} days.*"

    lines = [
        f"## Transaction History (last {days_back} days)",
        "| Date | Type | Symbol | Side | Qty | Net Amount | Description |",
        "|------|------|--------|------|-----|------------|-------------|",
    ]
    for tx in page.transactions:
        date = tx.timestamp.strftime("%Y-%m-%d %H:%M") if tx.timestamp else "—"
        ttype = f"{tx.type.value}"
        if tx.sub_type:
            ttype += f"/{tx.sub_type.value}"
        lines.append(
            f"| {date} | {ttype} | {tx.symbol or '—'} "
            f"| {tx.side.value if tx.side else '—'} | {tx.quantity or '—'} "
            f"| ${_dec(tx.net_amount)} | {tx.description or '—'} |"
        )

    if page.next_token:
        lines.append(f"\n*More transactions available (next_token: {page.next_token})*")

    return "\n".join(lines)


@mcp.tool()
async def health_check() -> str:
    """
    Check connectivity to Public.com API and verify credentials.

    Tests authentication by fetching the portfolio. Returns account ID,
    account type, number of positions, and buying power if successful.
    """
    try:
        sdk = await _get_client()
        portfolio = await sdk.get_portfolio()
        bp = portfolio.buying_power
        return (
            f"**Status:** Connected\n"
            f"**Account:** {portfolio.account_id} ({portfolio.account_type.value})\n"
            f"**Positions:** {len(portfolio.positions or [])}\n"
            f"**Open Orders:** {len([o for o in (portfolio.orders or []) if o.status not in {OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED}])}\n"
            f"**Buying Power:** ${_dec(bp.buying_power)}"
        )
    except Exception as e:
        return f"**Status:** Error\n**Detail:** {e}"


# =========================================================================
# Tier 2: Market Data
# =========================================================================


@mcp.tool()
async def get_quote(symbol: str) -> str:
    """
    Get a real-time quote for a single symbol (equity, ETF, or crypto).

    Args:
        symbol: Ticker symbol (e.g., "AAPL", "BTC-USD", "SPY").

    Returns last price, bid/ask with sizes, spread, volume, and
    open interest (for options).
    """
    sdk = await _get_client()
    itype = _infer_instrument_type(symbol)
    instrument = OrderInstrument(symbol=symbol, type=itype)
    quotes = await sdk.get_quotes([instrument])

    if not quotes:
        return f"*No quote available for {symbol}.*"

    q = quotes[0]
    spread = ""
    if q.bid is not None and q.ask is not None:
        spread = f" (spread: ${_dec(q.ask - q.bid)})"

    lines = [
        f"## {symbol}" + (f" ({itype.value})" if itype != InstrumentType.EQUITY else ""),
        f"**Last:** ${_dec(q.last)}" + (f" @ {q.last_timestamp}" if q.last_timestamp else ""),
        f"**Bid:** ${_dec(q.bid)} x {q.bid_size or '—'}",
        f"**Ask:** ${_dec(q.ask)} x {q.ask_size or '—'}{spread}",
        f"**Volume:** {q.volume or '—'}",
    ]
    if q.open_interest:
        lines.append(f"**Open Interest:** {q.open_interest}")

    return "\n".join(lines)


@mcp.tool()
async def get_quotes(symbols: list[str]) -> str:
    """
    Get real-time quotes for multiple symbols in a single call.

    Args:
        symbols: List of ticker symbols (e.g., ["AAPL", "GOOGL", "MSFT"]).

    Returns a comparison table with last price, bid, ask, spread,
    and volume for each symbol.
    """
    sdk = await _get_client()
    instruments = [
        OrderInstrument(symbol=s, type=_infer_instrument_type(s))
        for s in symbols
    ]
    quotes = await sdk.get_quotes(instruments)

    if not quotes:
        return "*No quotes available.*"

    lines = [
        "## Quotes",
        "| Symbol | Last | Bid | Ask | Spread | Volume |",
        "|--------|------|-----|-----|--------|--------|",
    ]
    for q in quotes:
        spread = ""
        if q.bid is not None and q.ask is not None:
            spread = f"${_dec(q.ask - q.bid)}"
        lines.append(
            f"| {q.instrument.symbol} | ${_dec(q.last)} "
            f"| ${_dec(q.bid)} | ${_dec(q.ask)} "
            f"| {spread or '—'} | {q.volume or '—'} |"
        )

    return "\n".join(lines)


@mcp.tool()
async def get_options_chain(symbol: str, expiration: str) -> str:
    """
    Get the full options chain for an underlying symbol and expiration date.

    Args:
        symbol: Underlying ticker (e.g., "AAPL", "SPY", "NVDA").
        expiration: Expiration date in YYYY-MM-DD format.

    Returns calls and puts tables with strike, last, bid, ask,
    volume, and open interest for each contract.
    """
    sdk = await _get_client()
    request = OptionChainRequest(
        instrument=OrderInstrument(symbol=symbol, type=InstrumentType.EQUITY),
        expiration_date=expiration,
    )
    chain = await sdk.get_option_chain(request)

    lines = [f"## {chain.base_symbol} Options — Exp {expiration}", ""]

    for label, contracts in [("CALLS", chain.calls), ("PUTS", chain.puts)]:
        if not contracts:
            lines.append(f"### {label}\n*No contracts.*\n")
            continue

        lines.append(f"### {label}")
        lines.append("| Contract | Last | Bid | Ask | Volume | OI |")
        lines.append("|----------|------|-----|-----|--------|----|")
        for c in contracts:
            lines.append(
                f"| {c.instrument.symbol} | ${_dec(c.last)} "
                f"| ${_dec(c.bid)} | ${_dec(c.ask)} "
                f"| {c.volume or '—'} | {c.open_interest or '—'} |"
            )
        lines.append("")

    return "\n".join(lines)


@mcp.tool()
async def get_option_greeks(osi_symbols: list[str]) -> str:
    """
    Get option Greeks for one or more OSI-normalized option symbols.

    Args:
        osi_symbols: List of OSI option symbols (e.g.,
            ["AAPL  260417C00200000"]). These are the contract symbols
            from the options chain, not the underlying ticker.

    Returns delta, gamma, theta, vega, rho, and implied volatility
    for each contract.
    """
    sdk = await _get_client()
    resp = await sdk.get_option_greeks(osi_symbols)

    if not resp.greeks:
        return "*No Greeks data available.*"

    lines = [
        "## Option Greeks",
        "| Symbol | Delta | Gamma | Theta | Vega | Rho | IV |",
        "|--------|-------|-------|-------|------|-----|----|",
    ]
    for g in resp.greeks:
        gv = g.greeks
        lines.append(
            f"| {g.symbol} | {gv.delta:.4f} | {gv.gamma:.4f} "
            f"| {gv.theta:.4f} | {gv.vega:.4f} | {gv.rho:.4f} "
            f"| {float(gv.implied_volatility):.2%} |"
        )

    return "\n".join(lines)


@mcp.tool()
async def get_expirations(symbol: str) -> str:
    """
    Get available option expiration dates for a symbol.

    Args:
        symbol: Underlying ticker (e.g., "AAPL", "SPY").

    Returns a list of available expiration dates in YYYY-MM-DD format.
    """
    sdk = await _get_client()
    request = OptionExpirationsRequest(
        instrument=OrderInstrument(symbol=symbol, type=InstrumentType.EQUITY),
    )
    resp = await sdk.get_option_expirations(request)

    if not resp.expirations:
        return f"*No option expirations found for {symbol}.*"

    lines = [f"## {symbol} Option Expirations", ""]
    for exp in resp.expirations:
        lines.append(f"- {exp}")

    return "\n".join(lines)


@mcp.tool()
async def list_instruments(type_filter: str = "EQUITY") -> str:
    """
    List tradeable instruments on Public.com.

    Args:
        type_filter: Instrument type — one of EQUITY, OPTION, CRYPTO,
            INDEX, ALT, TREASURY. Default "EQUITY".
            Note: BOND type has a known SDK parsing bug; avoid it.

    Returns a list of available symbols and their names.
    Limited to first 50 results.
    """
    from public_api_sdk.models import InstrumentsRequest
    from public_api_sdk.models.instrument import Trading

    sdk = await _get_client()

    request = InstrumentsRequest(
        type_filter=[InstrumentType(type_filter)],
    )
    resp = await sdk.get_all_instruments(request)
    instruments = (resp.instruments or [])[:50]

    if not instruments:
        return f"*No {type_filter} instruments found.*"

    lines = [f"## {type_filter} Instruments (first {len(instruments)})", ""]
    for inst in instruments:
        name = getattr(inst, "name", "")
        symbol = getattr(inst, "symbol", "")
        lines.append(f"- **{symbol}** — {name}")

    return "\n".join(lines)


# =========================================================================
# Tier 3: Pre-Trade Analysis
# =========================================================================


@mcp.tool()
async def preflight_order(
    symbol: str,
    side: str,
    quantity: int,
    limit_price: float,
) -> str:
    """
    Run a preflight check on an equity order WITHOUT placing it.

    Estimates cost, fees, buying power impact, and margin requirements.
    Use this to analyze a trade before committing.

    Args:
        symbol: Ticker symbol (e.g., "AAPL").
        side: "BUY" or "SELL".
        quantity: Number of shares.
        limit_price: Limit price in dollars (e.g., 150.00).
    """
    sdk = await _get_client()

    request = PreflightRequest(
        instrument=OrderInstrument(symbol=symbol, type=InstrumentType.EQUITY),
        order_side=OrderSide(side.upper()),
        order_type=OrderType.LIMIT,
        expiration=OrderExpirationRequest(time_in_force=TimeInForce.DAY),
        quantity=Decimal(str(quantity)),
        limit_price=Decimal(str(limit_price)),
    )
    resp = await sdk.perform_preflight_calculation(request)

    lines = [
        f"## Preflight: {side.upper()} {quantity} {symbol} @ ${limit_price:.2f}",
        "",
        f"**Order Value:** ${_dec(resp.order_value)}",
        f"**Estimated Cost:** ${_dec(resp.estimated_cost)}",
        f"**Estimated Quantity:** {resp.estimated_quantity or quantity}",
        f"**Commission:** ${_dec(resp.estimated_commission)} (commission-free)",
        f"**Buying Power Required:** ${_dec(resp.buying_power_requirement)}",
    ]

    if resp.estimated_proceeds:
        lines.append(f"**Estimated Proceeds:** ${_dec(resp.estimated_proceeds)}")

    if resp.regulatory_fees:
        rf = resp.regulatory_fees
        fee_parts = []
        if rf.sec_fee:
            fee_parts.append(f"SEC: ${_dec(rf.sec_fee)}")
        if rf.taf_fee:
            fee_parts.append(f"TAF: ${_dec(rf.taf_fee)}")
        if rf.orf_fee:
            fee_parts.append(f"ORF: ${_dec(rf.orf_fee)}")
        if fee_parts:
            lines.append(f"**Regulatory Fees:** {', '.join(fee_parts)}")

    if resp.margin_requirement:
        mr = resp.margin_requirement
        lines.append(f"**Margin (initial):** ${_dec(mr.long_initial_requirement)}")
        lines.append(f"**Margin (maintenance):** ${_dec(mr.long_maintenance_requirement)}")

    if resp.margin_impact:
        mi = resp.margin_impact
        lines.append(f"**Margin Impact:** {mi.margin_usage_impact or '—'}")

    return "\n".join(lines)


@mcp.tool()
async def preflight_credit_spread(
    symbol: str,
    option_type: str,
    expiration: str,
    sell_strike: float,
    buy_strike: float,
    quantity: int = 1,
    limit_price: float = 0.0,
) -> str:
    """
    Preflight a credit spread strategy WITHOUT placing it.

    For a bear call spread: option_type="CALL", sell_strike < buy_strike.
    For a bull put spread: option_type="PUT", sell_strike > buy_strike.

    Args:
        symbol: Underlying ticker (e.g., "SPY").
        option_type: "CALL" or "PUT".
        expiration: Expiration date YYYY-MM-DD.
        sell_strike: Strike price to sell.
        buy_strike: Strike price to buy (protection leg).
        quantity: Number of contracts (default 1).
        limit_price: Credit to receive in dollars (default 0 = market).
    """
    from public_api_sdk.models.order import OptionType as SdkOptionType

    sdk = await _get_client()
    opt_type = SdkOptionType.CALL if option_type.upper() == "CALL" else SdkOptionType.PUT

    resp = await sdk.strategy_preflight.credit_spread(
        symbol=symbol,
        option_type=opt_type,
        expiration_date=expiration,
        sell_strike=Decimal(str(sell_strike)),
        buy_strike=Decimal(str(buy_strike)),
        quantity=quantity,
        limit_price=Decimal(str(limit_price)),
    )

    width = abs(sell_strike - buy_strike)
    max_loss = width * 100 * quantity  # per contract, 100 shares

    lines = [
        f"## Credit Spread Preflight: {symbol} {option_type.upper()}",
        f"**Strategy:** {resp.strategy_name or 'Credit Spread'}",
        f"**Sell:** ${sell_strike} / **Buy:** ${buy_strike}",
        f"**Expiration:** {expiration}",
        f"**Quantity:** {quantity} contract(s)",
        "",
        f"**Order Value:** ${_dec(resp.order_value)}",
        f"**Estimated Cost:** ${_dec(resp.estimated_cost)}",
        f"**Estimated Proceeds:** ${_dec(resp.estimated_proceeds)}",
        f"**Buying Power Required:** ${_dec(resp.buying_power_requirement)}",
        f"**Max Loss (approx):** ${max_loss:.2f} (width x 100 x qty)",
        f"**Commission:** ${_dec(resp.estimated_commission)}",
    ]

    if resp.margin_requirement:
        mr = resp.margin_requirement
        lines.append(f"**Margin (initial):** ${_dec(mr.long_initial_requirement)}")

    if resp.legs:
        lines.append("")
        lines.append("### Legs")
        for leg in resp.legs:
            oci = leg.open_close_indicator.value if leg.open_close_indicator else "—"
            lines.append(
                f"- {leg.side.value} {leg.instrument.symbol} "
                f"({oci}, ratio: {leg.ratio_quantity})"
            )

    return "\n".join(lines)


@mcp.tool()
async def preflight_debit_spread(
    symbol: str,
    option_type: str,
    expiration: str,
    buy_strike: float,
    sell_strike: float,
    quantity: int = 1,
    limit_price: float = 0.0,
) -> str:
    """
    Preflight a debit spread strategy WITHOUT placing it.

    For a bull call spread: option_type="CALL", buy_strike < sell_strike.
    For a bear put spread: option_type="PUT", buy_strike > sell_strike.

    Args:
        symbol: Underlying ticker (e.g., "AAPL").
        option_type: "CALL" or "PUT".
        expiration: Expiration date YYYY-MM-DD.
        buy_strike: Strike price to buy.
        sell_strike: Strike price to sell (cap leg).
        quantity: Number of contracts (default 1).
        limit_price: Debit to pay in dollars (default 0 = market).
    """
    from public_api_sdk.models.order import OptionType as SdkOptionType

    sdk = await _get_client()
    opt_type = SdkOptionType.CALL if option_type.upper() == "CALL" else SdkOptionType.PUT

    resp = await sdk.strategy_preflight.debit_spread(
        symbol=symbol,
        option_type=opt_type,
        expiration_date=expiration,
        buy_strike=Decimal(str(buy_strike)),
        sell_strike=Decimal(str(sell_strike)),
        quantity=quantity,
        limit_price=Decimal(str(limit_price)),
    )

    width = abs(sell_strike - buy_strike)
    max_profit = width * 100 * quantity

    lines = [
        f"## Debit Spread Preflight: {symbol} {option_type.upper()}",
        f"**Strategy:** {resp.strategy_name or 'Debit Spread'}",
        f"**Buy:** ${buy_strike} / **Sell:** ${sell_strike}",
        f"**Expiration:** {expiration}",
        f"**Quantity:** {quantity} contract(s)",
        "",
        f"**Order Value:** ${_dec(resp.order_value)}",
        f"**Estimated Cost:** ${_dec(resp.estimated_cost)}",
        f"**Max Profit (approx):** ${max_profit:.2f} (width x 100 x qty)",
        f"**Buying Power Required:** ${_dec(resp.buying_power_requirement)}",
        f"**Commission:** ${_dec(resp.estimated_commission)}",
    ]

    if resp.margin_requirement:
        mr = resp.margin_requirement
        lines.append(f"**Margin (initial):** ${_dec(mr.long_initial_requirement)}")

    if resp.legs:
        lines.append("")
        lines.append("### Legs")
        for leg in resp.legs:
            oci = leg.open_close_indicator.value if leg.open_close_indicator else "—"
            lines.append(
                f"- {leg.side.value} {leg.instrument.symbol} "
                f"({oci}, ratio: {leg.ratio_quantity})"
            )

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main():
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
