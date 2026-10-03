"""Real Kalshi quotes for the crypto paper book (quote-fix, 2026-07).

Root cause this module retires: the crypto paper book NEVER traded against
real Kalshi quotes. ``bracket_scan.scan_and_register_sync`` fetched full
market dicts (carrying real ``yes_bid``/``yes_ask``) hourly, but the cache was
consumed only for bracket GEOMETRY; paper quotes were seeded from
``model_init_price`` (the model's own prediction → edge ≡ 0 → signal drought)
or a 50¢ default (→ fantasy 35-45¢ edges → 1300 signals/hr).

Two components:

- ``apply_scanned_quotes`` — harvest the REAL ``yes_bid``/``yes_ask`` already
  sitting in the scanned-market cache into the paper client
  (``PaperMarketClient.update_quote``, provenance ``kalshi_live``). Called at
  factory bootstrap and after every contract-refresh re-scan.
- ``KalshiQuoteFeed`` — a per-cycle-invoked, internally-throttled sweep that
  refreshes tracked contracts' quotes from the read-only PUBLIC Kalshi
  market endpoint between scans (same no-auth pattern as
  ``domains/crypto/data/kalshi_public_results.py`` — the paper unit has no
  Kalshi credentials). Full-sweep interval >= 120s, sequential requests,
  exponential backoff on 429/errors, circuit-breaker cooldown after repeated
  failures. Composed into the paper book's price feed chain by the factory so
  it rides the existing ``price_feed.update(contract_ids)`` per-cycle hook.

Never-degrade invariant (panel): a failed/degenerate fetch NEVER overwrites a
``kalshi_live`` quote — ``update_quote`` only applies sane two-sided quotes,
so a stale quote is degraded by AGE (the [trader.quote_quality] gate), not by
garbage.

Observe-only market data: this module reads public quotes, it never trades.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from sibyl.markets.paper_client import PaperMarketClient

logger = logging.getLogger(__name__)

# Public market endpoint — quotes are readable without auth (same host as the
# authenticated client, no signing). Mirrors kalshi_public_results.py.
_PUBLIC_MARKET_URL = "https://api.elections.kalshi.com/trade-api/v2/markets/{ticker}"

_DEFAULT_TIMEOUT_S = 10.0
#: Hard floor on the full-sweep interval (panel hardening): the sweep is a
#: courtesy refresher between hourly scans, not a streaming feed.
MIN_SWEEP_INTERVAL_S = 120.0
#: Inter-request pacing — Kalshi public API tolerates ~10 req/s; stay well under.
_INTER_REQUEST_SLEEP_S = 0.15
#: Exponential backoff bounds for 429/error responses.
_BACKOFF_START_S = 1.0
_BACKOFF_MAX_S = 30.0
#: Circuit breaker: consecutive failures before the sweep cools down.
_DEFAULT_MAX_CONSECUTIVE_FAILURES = 5
_DEFAULT_COOLDOWN_S = 900.0
#: Contract-id prefixes treated as crypto scalar-bracket tickers (the series
#: the bracket scan tracks: KX{ASSET}...).
_CRYPTO_TICKER_PREFIXES: tuple[str, ...] = ("KXBTC", "KXETH")

#: Weather's tracked universe is every `KXHIGH*` series (factory `_WEATHER_SERIES`),
#: so one prefix covers it. Pinned by a test against that list — a prefix that
#: misses a series drops it from the sweep silently, which is the failure mode
#: this whole wire exists to end.
_WEATHER_TICKER_PREFIXES: tuple[str, ...] = ("KXHIGH",)

#: Which ticker families a domain needs swept for real two-sided quotes. A domain
#: absent here has no venue quote source and gets no sweep — deliberately empty
#: rather than "everything", so adding a domain is a decision someone makes.
_DOMAIN_QUOTE_PREFIXES: dict[str, tuple[str, ...]] = {
    "crypto": _CRYPTO_TICKER_PREFIXES,
    "weather": _WEATHER_TICKER_PREFIXES,
}


def quote_feed_prefixes(domain_names: Iterable[str]) -> tuple[str, ...]:
    """Ticker prefixes one shared sweep must cover for ``domain_names``.

    Returns ``()`` when no enabled domain has a venue quote source, which the
    caller reads as "do not build the feed at all".

    ONE sweep serves every domain rather than one feed per domain: a second venue
    caller means two notions of "now" and two rate-limit budgets, and the quote
    has to be contemporaneous with the model snapshot it will be compared
    against.
    """
    out: list[str] = []
    for domain in domain_names:
        for prefix in _DOMAIN_QUOTE_PREFIXES.get(domain, ()):
            if prefix not in out:
                out.append(prefix)
    return tuple(out)


class QuoteFetchRateLimited(Exception):
    """Raised by a fetcher when the venue answered 429 (backoff + count as failure)."""


def apply_scanned_quotes(
    paper_client: PaperMarketClient | Any,
    contract_ids: Iterable[str],
) -> int:
    """Install the REAL yes_bid/yes_ask from the scanned-market cache.

    For every contract id with an entry in the bracket-scan cache carrying a
    sane two-sided quote, calls ``paper_client.update_quote(...)`` with
    provenance ``kalshi_live``. Degenerate/one-sided scan rows are skipped
    (update_quote re-validates anyway). Unregistered contracts are skipped
    fail-soft. Returns the number of contracts whose quote was applied.
    """
    from sibyl.domains.crypto.bracket_scan import get_scanned_market
    from sibyl.markets.paper_client import two_sided_quote_ok

    update_quote = getattr(paper_client, "update_quote", None)
    if update_quote is None:
        return 0

    applied = 0
    for cid in contract_ids:
        market = get_scanned_market(cid)
        if not market:
            continue
        bid = market.get("yes_bid")
        ask = market.get("yes_ask")
        if not two_sided_quote_ok(bid, ask):
            continue
        try:
            update_quote(cid, bid, ask, source="kalshi_live")
            applied += 1
        except Exception:  # noqa: BLE001 — one bad contract never blanks the harvest
            logger.debug("apply_scanned_quotes: update failed for %s", cid, exc_info=True)
    return applied


async def _fetch_public_quote(
    client: Any, contract_id: str, *, timeout_s: float = _DEFAULT_TIMEOUT_S
) -> tuple[int, int] | None:
    """One public GET → (yes_bid, yes_ask) cents, or None (missing/degenerate).

    Raises ``QuoteFetchRateLimited`` on HTTP 429 so the sweep backs off; any
    other non-200 / parse problem returns None (skip, never guess).
    """
    resp = await client.get(_PUBLIC_MARKET_URL.format(ticker=contract_id), timeout=timeout_s)
    if resp.status_code == 429:
        raise QuoteFetchRateLimited(contract_id)
    if resp.status_code != 200:
        return None
    market = (resp.json() or {}).get("market") or {}
    # The listing's two PRICE fields only, through the same legacy conversion
    # parse_market_listing uses for them, kept byte-identical through weather v3 look-1
    # (#2473; schemas.legacy_listing_price_cents). Not the whole listing parse, so the weather
    # quote path depends on nothing else in the listing, and PR-1b switches one place.
    from sibyl.exchanges.kalshi.schemas import legacy_listing_price_cents
    from sibyl.markets.paper_client import two_sided_quote_ok

    bid = legacy_listing_price_cents(market, "yes_bid")
    ask = legacy_listing_price_cents(market, "yes_ask")
    if not two_sided_quote_ok(bid, ask):
        return None
    return int(bid), int(ask)  # type: ignore[arg-type]


class KalshiQuoteFeed:
    """Throttled real-quote sweep for tracked contracts (paper book).

    Price-feed-interface compatible (``async update(contract_ids)`` +
    ``refresh_assets`` no-op) so the factory composes it into the existing
    per-cycle ``price_feed.update`` chain — no new LiveTrader hook.

    Internally throttled:
    - a full sweep runs at most once per ``sweep_interval_s`` (floored at
      ``MIN_SWEEP_INTERVAL_S`` by the factory);
    - requests are SEQUENTIAL with pacing sleeps;
    - a 429 or error backs off exponentially (1s → 30s cap) and counts toward
      the circuit breaker;
    - after ``max_consecutive_failures`` failures in a row the circuit opens
      for ``cooldown_s`` (no requests at all), then closes and retries.

    A failed fetch never degrades an installed quote (update_quote is only
    called on sane two-sided data) — staleness handles the rest.
    """

    def __init__(
        self,
        paper_client: PaperMarketClient | Any,
        *,
        sweep_interval_s: float = MIN_SWEEP_INTERVAL_S,
        timeout_s: float = _DEFAULT_TIMEOUT_S,
        max_consecutive_failures: int = _DEFAULT_MAX_CONSECUTIVE_FAILURES,
        cooldown_s: float = _DEFAULT_COOLDOWN_S,
        contract_prefixes: tuple[str, ...] = _CRYPTO_TICKER_PREFIXES,
        fetcher: Callable[[str], Awaitable[tuple[int, int] | None]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._paper = paper_client
        self._sweep_interval_s = float(sweep_interval_s)
        self._timeout_s = timeout_s
        self._max_failures = max(1, int(max_consecutive_failures))
        self._cooldown_s = float(cooldown_s)
        self._prefixes = tuple(p.upper() for p in contract_prefixes)
        self._fetcher = fetcher  # test seam; None → public httpx fetch
        self._clock = clock
        self._sleep = sleep

        self._last_sweep_at: float | None = None
        self._consecutive_failures = 0
        self._cooldown_until: float | None = None
        self._backoff_s = _BACKOFF_START_S
        # Ops counters (read by tests + debuggable via logs).
        self.sweeps = 0
        self.quotes_applied = 0
        self.fetch_failures = 0

    async def refresh_assets(self, assets: list[str] | None = None) -> None:
        """No-op — quotes come from the public market endpoint, not an asset feed."""

    def _tracked(self, contract_id: str) -> bool:
        """Is this contract in the sweep's universe?

        Named for what it asks, not for one domain: this was `_is_crypto` while
        crypto was the only domain with a quote source, and a name that encodes
        that assumption is how the assumption survives being wrong.
        """
        return contract_id.upper().startswith(self._prefixes)

    async def update(self, contract_ids: list[str]) -> None:
        """Sweep tracked contracts' quotes — internally throttled."""
        now = self._clock()
        if self._cooldown_until is not None:
            if now < self._cooldown_until:
                return
            # Cooldown elapsed — close the circuit and try again.
            self._cooldown_until = None
            self._consecutive_failures = 0
            self._backoff_s = _BACKOFF_START_S
        if self._last_sweep_at is not None and (now - self._last_sweep_at) < self._sweep_interval_s:
            return
        targets = [cid for cid in contract_ids if self._tracked(cid)]
        if not targets:
            return
        self._last_sweep_at = now
        self.sweeps += 1
        try:
            if self._fetcher is not None:
                await self._sweep(targets, self._fetcher)
            else:
                import httpx

                async with httpx.AsyncClient(timeout=self._timeout_s) as client:

                    async def _fetch(cid: str) -> tuple[int, int] | None:
                        return await _fetch_public_quote(client, cid, timeout_s=self._timeout_s)

                    await self._sweep(targets, _fetch)
        except Exception:  # noqa: BLE001 — the sweep must never break the poll cycle
            logger.warning("quote sweep failed (client setup)", exc_info=True)

    async def _sweep(
        self,
        targets: list[str],
        fetch: Callable[[str], Awaitable[tuple[int, int] | None]],
    ) -> None:
        applied = 0
        for cid in targets:
            try:
                quote = await fetch(cid)
            except QuoteFetchRateLimited:
                if await self._register_failure(f"429 for {cid}"):
                    return
                continue
            except Exception:  # noqa: BLE001 — one bad contract never blanks the sweep
                if await self._register_failure(f"fetch error for {cid}"):
                    return
                continue
            # Success path (including quote=None: a finalized/absent/one-sided
            # market is a valid answer, NOT a venue failure).
            self._consecutive_failures = 0
            self._backoff_s = _BACKOFF_START_S
            if quote is not None:
                try:
                    self._paper.update_quote(cid, quote[0], quote[1], source="kalshi_live")
                    applied += 1
                except Exception:  # noqa: BLE001
                    logger.debug("quote sweep: update_quote failed for %s", cid, exc_info=True)
            await self._sleep(_INTER_REQUEST_SLEEP_S)
        if applied:
            self.quotes_applied += applied
            logger.info("quote sweep: refreshed %d/%d tracked quotes", applied, len(targets))

    async def _register_failure(self, what: str) -> bool:
        """Book-keep a fetch failure. Returns True when the circuit opened."""
        self.fetch_failures += 1
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._max_failures:
            self._cooldown_until = self._clock() + self._cooldown_s
            logger.warning(
                "quote sweep: circuit OPEN after %d consecutive failures (%s) — "
                "cooling down %.0fs; installed quotes retained and age-degraded",
                self._consecutive_failures,
                what,
                self._cooldown_s,
            )
            return True
        logger.debug(
            "quote sweep: %s (failure %d/%d) — backing off %.1fs",
            what,
            self._consecutive_failures,
            self._max_failures,
            self._backoff_s,
        )
        await self._sleep(self._backoff_s)
        self._backoff_s = min(_BACKOFF_MAX_S, self._backoff_s * 2)
        return False
