"""src/sibyl/trading/basis/ibkr_data.py — IBKR delayed-quote adapter for CME micro BTC/ETH futures.

Phase-0 findings
----------------
The IBKR paper gateway (port 4002) has **no** real-time CME subscription.
``reqMktData`` in real-time mode (marketDataType=1) returns NaN for bid/ask
with Error 354 ("No market data permissions for …").  Delayed data
(marketDataType=3) is free and returns bid/ask approximately 15 minutes behind
the live CME feed; ``ticker.close`` carries the **prior CME settlement price**.

This adapter therefore calls ``ib.reqMarketDataType(3)`` immediately after
connect, before any ``reqMktData``.

Delay contract
--------------
``quote_ts`` on every :class:`RawFuturesQuote` is the UTC wall-clock time at
which the adapter read the ticker (≈15 min *ahead* of the prices in bid/ask).
The orchestrator compensates by matching Kraken's historical trade tape at
``quote_ts − 15 min`` (the delayed-feed offset), and rejects any futures quote
whose ``quote_ts`` is older than
:attr:`~sibyl.trading.basis.config.BasisHarvestConfig.futures_quote_max_age_s`.

NaN handling (split responsibility)
------------------------------------
* NaN **bid** or **ask**: quote **dropped** — the futures leg cannot be priced.
* NaN **close**: quote **kept** — bid/ask are the entry-critical fields.
  ``prior_settlement_cents`` becomes ``None`` and the ledger's ``mark_to_market``
  fails closed (that day's MTM/NAV point is skipped, no VM sweep); the CYCLE
  still succeeds and the position is NOT force-closed on a NaN close alone.
* ``open_interest``: ``None`` when the delayed feed returns NaN — the planner's
  OI floor gate then treats ``None`` as INERT (the floor is disabled, not
  closed), so a missing OI field never blocks entry.

Production usage
----------------
::

    import asyncio
    from sibyl.trading.basis.ibkr_data import fetch_quotes

    quotes = asyncio.run(fetch_quotes(["MBT", "MET"]))

Test injection (no network, no ib_async import)
-----------------------------------------------
::

    quotes = asyncio.run(
        fetch_quotes(["MBT"], ib=fake_ib, settle_seconds=0)
    )

``fake_ib`` must implement: ``reqContractDetailsAsync`` (async),
``reqMarketDataType``, ``reqMktData``, ``cancelMktData``; and optionally
``qualifyContractsAsync``, ``connectAsync``, ``disconnect``.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

# Dedicated clientId for this adapter; must not collide with other IBKR clients
# running on the same gateway (e.g. the main IBKRClient uses clientId=1).
_CLIENT_ID: int = 83
_CONNECT_TIMEOUT: float = 20.0


@dataclass(frozen=True)
class RawFuturesQuote:
    """A single delayed CME futures quote as returned by the IBKR adapter.

    Parameters
    ----------
    root:
        CME root symbol, e.g. ``"MBT"`` or ``"MET"``.
    expiry_yyyymmdd:
        Expiry date string as returned by IBKR
        (``lastTradeDateOrContractMonth``), e.g. ``"20260919"``.
    bid:
        Best bid price from the delayed feed (≈15 min behind live CME).
    ask:
        Best ask price from the delayed feed (≈15 min behind live CME).
    close:
        Prior session CME settlement price.  May be ``float('nan')`` when the
        delayed feed has not yet populated the field — callers must guard with
        ``math.isnan(close)`` before using it for MTM.
    open_interest:
        Open interest from the delayed feed, or ``None`` when the feed returns
        NaN (delayed subscriptions often lack OI).
    quote_ts:
        UTC wall-clock time at which the adapter read the ticker.  The actual
        market data embedded in ``bid`` / ``ask`` is ≈15 min older; the
        orchestrator accounts for this by matching Kraken history at
        ``quote_ts − 15 min`` and rejects quotes older than
        ``futures_quote_max_age_s``.
    """

    root: str
    expiry_yyyymmdd: str
    bid: float
    ask: float
    close: float
    open_interest: float | None
    quote_ts: datetime


async def fetch_quotes(
    roots: list[str],
    *,
    ib: object | None = None,
    host: str | None = None,
    port: int | None = None,
    max_expiries_per_root: int = 4,
    settle_seconds: float = 8.0,
) -> list[RawFuturesQuote]:
    """Fetch delayed CME futures quotes for *roots* via the IBKR TWS API.

    Parameters
    ----------
    roots:
        CME root symbols to quote, e.g. ``["MBT", "MET"]``.
    ib:
        Pre-connected IB instance (duck-typed).  When ``None`` the function
        creates, connects, and disconnects a fresh ``ib_async.IB()`` using
        ``IBKRAuth.from_env()`` for host/port resolution.  When supplied (test
        path) the caller is responsible for the connection lifecycle; this
        function will not call ``connectAsync`` or ``disconnect``.
    host:
        IB Gateway host override.  Falls back to ``IBKRAuth.from_env().host``
        (``127.0.0.1``) when ``None``.
    port:
        IB Gateway port override.  Falls back to ``IBKRAuth.from_env().port``
        (``4002`` paper) when ``None``.
    max_expiries_per_root:
        Maximum number of nearest-expiry contracts to quote per root.
    settle_seconds:
        Seconds to wait for the delayed data stream to populate after
        ``reqMktData`` (default 8 s in production; pass ``0`` in tests).

    Returns
    -------
    list[RawFuturesQuote]
        Quotes sorted by ``(root, expiry_yyyymmdd)``.  Quotes with NaN ``bid``
        or NaN ``ask`` are dropped (see module docstring for NaN policy).
        Fail-loud on per-root enumeration errors: an exception on root N propagates
        and discards earlier roots' quotes — the orchestrator treats any raise as a
        skipped cycle (fail-closed), so partial data is never half-consumed.
    """
    _owns_connection = ib is None
    if _owns_connection:
        ib = await _connect(host, port)

    try:
        # CRITICAL: reqMarketDataType(3) MUST be called before any reqMktData.
        # Phase-0: real-time mode (type=1) returns NaN + Error 354 on paper gateway.
        ib.reqMarketDataType(3)  # type: ignore[union-attr]

        quotes: list[RawFuturesQuote] = []
        for root in roots:
            root_quotes = await _fetch_root(
                ib,
                root,
                max_expiries=max_expiries_per_root,
                settle_seconds=settle_seconds,
            )
            quotes.extend(root_quotes)

        return sorted(quotes, key=lambda q: (q.root, q.expiry_yyyymmdd))

    finally:
        if _owns_connection:
            ib.disconnect()  # type: ignore[union-attr]


async def _connect(host: str | None, port: int | None) -> object:
    """Import ib_async lazily and connect to IB Gateway.

    Lazy import keeps ib_async off the import path in tests — the production
    dependency is never loaded when ``ib`` is injected.
    """
    import ib_async  # type: ignore[import]  # optional prod dependency

    from sibyl.exchanges.ibkr.auth import IBKRAuth

    auth = IBKRAuth.from_env()
    _host = host if host is not None else auth.host
    _port = port if port is not None else auth.port

    ib = ib_async.IB()
    await ib.connectAsync(_host, _port, clientId=_CLIENT_ID, timeout=_CONNECT_TIMEOUT)
    logger.info("ibkr_data: connected to %s:%d (clientId=%d)", _host, _port, _CLIENT_ID)
    return ib


async def _fetch_root(
    ib: object,
    root: str,
    *,
    max_expiries: int,
    settle_seconds: float,
) -> list[RawFuturesQuote]:
    """Enumerate and quote the nearest *max_expiries* contracts for *root*.

    Subscribes all contracts in a single batch, waits ``settle_seconds`` for
    the delayed feed to populate, then cancels every subscription in a
    ``finally`` block — including on exception paths.
    """
    # Lazy ib_async import: tests never reach this branch (ib is always injected).
    try:
        from ib_async import Future  # type: ignore[import]
    except ImportError:
        Future = _MinimalFuture  # type: ignore[misc, assignment]

    template = Future(symbol=root, exchange="CME", currency="USD")
    details = await ib.reqContractDetailsAsync(template)  # type: ignore[attr-defined]

    if not details:
        logger.warning("ibkr_data: no contract details for root=%s", root)
        return []

    # Sort ascending by expiry → nearest contracts first.
    details_sorted = sorted(
        details,
        key=lambda d: d.contract.lastTradeDateOrContractMonth,
    )
    nearest = details_sorted[:max_expiries]
    contracts = [d.contract for d in nearest]

    # Subscribe the full batch before sleeping so the settle window is shared.
    subscribed: list[object] = []
    tickers: list[object] = []
    try:
        for contract in contracts:
            # Generic tick 588 = Futures Open Interest. The previous "86" was
            # NEVER legal for FUT: since ~2026-07-13 the gateway hard-rejects
            # it (Warning 321 "Incorrect generic tick list of 86 ... Legal:
            # ... 588(Futures Open Interest)"), and an invalid tick list fails
            # the WHOLE reqMktData validation — no subscription, all-NaN
            # tickers, and the finally-cancel throws Error 300 ("Can't find
            # EId"). That was the entire quotes_fetched=0 outage of Jul 13-16.
            ticker = ib.reqMktData(contract, "588", False, False)  # type: ignore[attr-defined]
            tickers.append(ticker)
            subscribed.append(contract)

        # Allow the delayed feed time to push data into the tickers.
        await asyncio.sleep(settle_seconds)

        now_utc = datetime.now(UTC)
        quotes: list[RawFuturesQuote] = []
        for contract, ticker in zip(contracts, tickers):
            expiry = contract.lastTradeDateOrContractMonth
            try:
                bid = _as_float(_safe_attr(ticker, "bid"))
                ask = _as_float(_safe_attr(ticker, "ask"))
                close = _as_float(_safe_attr(ticker, "close"))
                oi_raw = _as_float(_safe_attr(ticker, "futuresOpenInterest"))
            except Exception:
                logger.exception(
                    "ibkr_data: unexpected error reading ticker for %s %s — skipping",
                    root,
                    expiry,
                )
                continue

            if math.isnan(bid) or math.isnan(ask):
                logger.debug(
                    "ibkr_data: dropping %s %s — NaN bid or ask (bid=%s ask=%s)",
                    root,
                    expiry,
                    bid,
                    ask,
                )
                continue

            # NaN open_interest → None (delayed feed often lacks OI).
            oi: float | None = None if math.isnan(oi_raw) else oi_raw

            quotes.append(
                RawFuturesQuote(
                    root=root,
                    expiry_yyyymmdd=expiry,
                    bid=bid,
                    ask=ask,
                    close=close,
                    open_interest=oi,
                    quote_ts=now_utc,
                )
            )

        return quotes

    finally:
        # Cancel every subscription that was opened, even on exception paths.
        for contract in subscribed:
            try:
                ib.cancelMktData(contract)  # type: ignore[attr-defined]
            except Exception:
                logger.exception(
                    "ibkr_data: cancelMktData failed for %s %s",
                    root,
                    getattr(contract, "lastTradeDateOrContractMonth", "?"),
                )


def _safe_attr(obj: object, name: str) -> object:
    """Return ``getattr(obj, name)`` or ``None`` if the access raises.

    Ticker attributes are exposed as properties in ib_async and can raise
    (e.g. ``RuntimeError: ticker not subscribed``).  Treating any access
    failure as "unavailable" (→ NaN via :func:`_as_float`) keeps the adapter
    from crashing on partially-populated tickers.
    """
    try:
        return getattr(obj, name)
    except Exception:
        return None


def _as_float(value: object) -> float:
    """Coerce *value* to ``float``; ``None`` or unconvertible values → NaN."""
    if value is None:
        return float("nan")
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float("nan")


class _MinimalFuture:
    """Minimal stand-in for ``ib_async.Future`` when ib_async is absent (test path).

    Stores all constructor keyword arguments as instance attributes so that
    ``contract.symbol`` / ``contract.exchange`` / ``contract.currency`` resolve
    correctly when the fake IB's ``reqContractDetailsAsync`` inspects the
    template.
    """

    def __init__(self, **kwargs: object) -> None:
        for key, val in kwargs.items():
            setattr(self, key, val)
