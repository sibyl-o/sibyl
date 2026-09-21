"""Live Kalshi scan for crypto scalar-bracket markets.

Replaces the synthetic ``generate_paper_contracts`` (which fabricated
single-threshold ``T{spot*(1+off)}`` / ``B{spot*(1-off)}`` tickers that don't
match Kalshi's real bracket structure) with a live scan that returns real
market objects carrying ``strike_type``/``floor_strike``/``cap_strike``.

Selection: per asset, the **soonest-expiring event** is kept (fastest settlement
feedback for the flywheel, and a single coherent bracket ladder for the
event-ladder band-prob model), reduced to both open-ended tails plus the
``cap_between`` between-brackets nearest spot. Capping the universe is the fix
for the cohort's per-cycle volume blow-up (a full series is ~hundreds of
markets); a focused ladder around spot carries the tradeable information.

Sync wrapper mirrors ``generate_{nhl,mlb,nfl}_contracts_sync`` so the factory
and the cohort daemon can call it from synchronous code.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.exchanges.kalshi.client import KalshiClient

logger = logging.getLogger(__name__)

DEFAULT_CAP_BETWEEN_PER_ASSET = 8


def _mid(market: dict) -> float | None:
    floor = market.get("floor_strike")
    cap = market.get("cap_strike")
    if floor is not None and cap is not None:
        return (float(floor) + float(cap)) / 2.0
    if floor is not None:
        return float(floor)
    if cap is not None:
        return float(cap)
    return None


def select_event_ladder(
    markets: list[dict],
    spot: float | None,
    *,
    cap_between: int = DEFAULT_CAP_BETWEEN_PER_ASSET,
) -> list[dict]:
    """Reduce a series' open markets to one event's tradeable bracket ladder.

    Keeps the soonest-expiring event's two tails (greater/less) plus the
    ``cap_between`` between-brackets nearest ``spot``. When ``spot`` is unknown
    the between-brackets are taken in ascending floor order (deterministic).
    """
    bracket = [m for m in markets if m.get("strike_type") in ("greater", "less", "between")]
    if not bracket:
        return []

    # Group by event; choose the soonest-expiring (by expiry, then event_ticker).
    by_event: dict[str, list[dict]] = {}
    for m in bracket:
        by_event.setdefault(m.get("event_ticker") or "", []).append(m)

    def _event_key(item: tuple[str, list[dict]]) -> tuple[str, str]:
        ev, ms = item
        expiries = [str(m.get("expiry") or "") for m in ms if m.get("expiry")]
        return (min(expiries) if expiries else "~", ev)

    _, chosen = min(by_event.items(), key=_event_key)

    tails = [m for m in chosen if m.get("strike_type") in ("greater", "less")]
    between = [m for m in chosen if m.get("strike_type") == "between"]
    if spot is not None:
        between.sort(key=lambda m: abs((_mid(m) or 0.0) - spot))
    else:
        between.sort(key=lambda m: _mid(m) or 0.0)
    return tails + between[:cap_between]


async def scan_crypto_bracket_markets(
    client: KalshiClient,
    assets: tuple[str, ...] | list[str],
    spot: dict[str, float],
    *,
    cap_between: int = DEFAULT_CAP_BETWEEN_PER_ASSET,
    status: str = "open",
    register_full: bool = False,
) -> list[dict]:
    """Scan live Kalshi crypto series → capped list of bracket-aware market dicts.

    Per-asset failures are logged and skipped (one bad series never blanks the
    whole scan). Returns ``parse_market_listing`` dicts (carry strike_type/
    floor/cap). Empty list when nothing is reachable — caller falls back.

    ``register_full`` (P1a wiring, 2026-07-14): the RETURNED list is the capped
    soonest-expiring ladder for TRADING, but ``select_event_ladder`` drops every
    non-soonest event — so the coherent-partition model path
    (``scanned_event_ladder`` → ``band_probabilities``) can only score the soonest
    event, and every other open event the daemon still scores (they persist in
    the paper client) falls through to the old incoherent per-contract path. When
    ``register_full`` is True we publish ALL open events' bracket markets into the
    scoring cache so ANY open event scores coherently, DECOUPLING "registered for
    scoring geometry" (all events) from "traded" (the capped soonest ladder).
    """
    out: list[dict] = []
    full: list[dict] = []
    for asset in assets:
        series = f"KX{asset.upper()}"
        try:
            markets = await client.get_markets(series_ticker=series, status=status)
        except Exception:  # noqa: BLE001 — one series down never blanks the scan
            logger.warning("crypto bracket scan failed for %s", series, exc_info=True)
            continue
        if register_full:
            full.extend(
                m
                for m in markets
                if m.get("strike_type") in ("greater", "less", "between") and m.get("ticker")
            )
        ladder = select_event_ladder(markets, spot.get(asset.upper()), cap_between=cap_between)
        out.extend(ladder)
    if register_full:
        if full:
            # Publish ALL open events' ladders for coherent SCORING (not just the
            # capped soonest one that's TRADED). replace=True (explicit — the
            # wholesale swap is load-bearing) ages stale/settled events out each
            # refresh so the cache never accumulates.
            register_scanned_markets(full, replace=True)
            logger.debug(
                "crypto scan registered %d markets for scoring (%d traded)", len(full), len(out)
            )
        else:
            # Total scan failure (every series errored / no bracket geometry) → an
            # empty `full` would WIPE the scoring cache and starve predict_full's
            # coherent path until the next good scan. Preserve the last good
            # snapshot instead: bracket boundaries are fixed per event, so a stale
            # snapshot stays correct for any still-open event, and this can't touch
            # trading (the returned traded ladder is independent of the cache).
            logger.warning("crypto scan produced 0 scoring markets; preserving existing cache")
    return out


def scan_crypto_bracket_markets_sync(
    client: KalshiClient,
    assets: tuple[str, ...] | list[str],
    spot: dict[str, float],
    *,
    cap_between: int = DEFAULT_CAP_BETWEEN_PER_ASSET,
    status: str = "open",
) -> list[dict]:
    """Synchronous wrapper for callers without an event loop (factory/daemon).

    Scans AND closes ``client`` inside the same ``asyncio.run`` loop. The caller
    MUST pass a FRESH client per call (the cohort daemon builds one per cycle via
    its ``client_factory``): a persistent ``KalshiClient`` reused across calls
    binds its httpx HTTP/2 keep-alive pool to the first loop, and when a later
    ``asyncio.run`` closes its loop the surviving connections finalize against the
    dead loop → ``RuntimeError: Event loop is closed`` (2652/day on gmk). Closing
    in-loop here, paired with a fresh client per call, eliminates that.
    """
    import asyncio

    async def _run() -> list[dict]:
        try:
            return await scan_crypto_bracket_markets(
                client, assets, spot, cap_between=cap_between, status=status
            )
        finally:
            close = getattr(client, "close", None)
            if close is not None:
                try:
                    await close()
                except Exception:  # noqa: BLE001 — close failure must not mask the scan
                    pass

    return asyncio.run(_run())


def markets_to_synthetic(contract_ids: list[str]) -> list[dict[str, Any]]:
    """Wrap synthetic contract-id strings as minimal market dicts (no geometry).

    Lets the offline/CI fallback path (``generate_paper_contracts``) flow through
    the same market-dict pipeline. These dicts carry no ``strike_type``, and since
    #2283 ``parse_from_market`` REFUSES such a dict (returns ``None``) instead of
    falling back to the ticker letter — the letter labels the rung, it does not
    say which side settles YES. So a cycle that lands here scores nothing and
    says so; it no longer scores a guessed direction.
    """
    return [{"ticker": cid} for cid in contract_ids]


# ── scanned-market cache ─────────────────────────────────────────────
# Process-global cache of the latest scanned bracket markets, keyed by ticker.
# The cohort daemon threads market dicts to parse_from_market directly, but the
# production LiveTrader path reaches the model through the generic
# ``DomainRegistry.parse_contract → CryptoContractParser.parse(contract_id)``
# (string only — no market dict in scope). This cache lets ``parse`` look up the
# authoritative geometry for a known scanned contract so the production trader
# becomes bracket-aware WITHOUT rewiring the generic registry. Empty by default
# → ``parse`` behaves string-only (CI/tests + any non-scanned contract).

_SCANNED_MARKETS: dict[str, dict[str, Any]] = {}

# When the cache was last published. The quotes inside ``_SCANNED_MARKETS`` are
# observations, and an observation without a time is unfalsifiable — a stalled
# scanner leaves a populated cache that reads as current forever, which is the
# dead-producer failure this repo has hit before (row-count checks catch MISSING
# rows, not DEAD ones). Consumers that turn a cached quote into a recorded
# measurement MUST bound its age; see ``scanned_at``.
_SCANNED_AT: datetime | None = None


def register_scanned_markets(markets: list[dict[str, Any]], *, replace: bool = True) -> None:
    """Publish the latest scan into the global cache (keyed by ticker).

    ``replace=True`` (default) swaps the cache wholesale so stale contracts age
    out each refresh; the production refresher re-scans the full ladder hourly.

    Stamps ``_SCANNED_AT`` so a consumer can distinguish "quoted a moment ago"
    from "quoted before the scanner died". The stamp is taken on WRITE, not on
    read, and only when rows actually arrive.
    """
    global _SCANNED_MARKETS, _SCANNED_AT
    new = {m["ticker"]: m for m in markets if m.get("ticker") and m.get("strike_type")}
    if replace:
        _SCANNED_MARKETS = new
    else:
        _SCANNED_MARKETS.update(new)
    # Only a scan that produced usable rows counts as an observation. Stamping
    # unconditionally would recreate the freshness-measured-on-the-attempt bug:
    # an upstream returning nothing would read as perfectly fresh.
    if new:
        _SCANNED_AT = datetime.now(UTC)


def scanned_at() -> datetime | None:
    """When the cache was last populated, or None if it never was.

    Timezone-aware (UTC). Callers comparing against ``datetime.now(UTC)`` get a
    real age; a naive stamp would raise on subtraction rather than silently
    mis-compare, but returning aware keeps the contract explicit.
    """
    return _SCANNED_AT


def get_scanned_market(contract_id: str) -> dict[str, Any] | None:
    """Authoritative market dict for a scanned contract, or None if unknown."""
    return _SCANNED_MARKETS.get(contract_id)


def scanned_event_ladder(event_ticker: str) -> list[dict[str, Any]]:
    """All scanned bracket markets for one event — the ladder that gets RECORDED.

    P1a scores the coherent partition (``event_ladder.band_probabilities``) over
    this set, which is exactly what the alpha ledger records (the strategy scores
    the scanned contracts). A COMPLETE bounded ladder — both tails plus contiguous
    ``between`` brackets, i.e. an event whose full partition fits under
    ``DEFAULT_CAP_BETWEEN_PER_ASSET`` betweens — telescopes to ~1 and passes the
    Σp firewall. An event whose full ladder exceeds the trade cap keeps a GAP
    between the capped betweens and the tails, so its recorded partition telescopes
    to <1 and stays dropped (that is P1b: record the full ladder for scoring). The
    cache is fresh at PREDICT time (the production scan registers it each cycle),
    so the coherent probs are computed then and recorded; the RPS scorer later
    reads the already-coherent recorded values. Empty when the event isn't scanned
    (caller falls back to the per-contract path).
    """
    from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

    return [
        m
        for m in _SCANNED_MARKETS.values()
        if m.get("strike_type") in ("greater", "less", "between")
        and m.get("ticker")
        and scalar_bracket_event_id(str(m["ticker"])) == event_ticker
    ]


def clear_scanned_markets() -> None:
    """Drop the cache (test isolation + explicit reset)."""
    global _SCANNED_MARKETS, _SCANNED_AT
    _SCANNED_MARKETS = {}
    # Clearing the rows must clear the stamp too, or an emptied cache would
    # still report a recent observation time.
    _SCANNED_AT = None


def scan_and_register_sync(
    assets: tuple[str, ...] | list[str],
    spot: dict[str, float],
    *,
    cap_between: int = DEFAULT_CAP_BETWEEN_PER_ASSET,
) -> list[str]:
    """Create a Kalshi client, scan the bracket ladders, register the cache, and
    return the contract_ids — closing the client. For the production LiveTrader
    contract source: the returned ids are real bracket tickers and their geometry
    is in the scanned-market cache, so ``CryptoContractParser.parse`` resolves
    them bracket-aware. Returns ``[]`` on failure (caller falls back to synthetic).
    """
    import asyncio

    from sibyl.exchanges.kalshi.auth import KalshiAuth
    from sibyl.exchanges.kalshi.client import KalshiClient

    async def _run() -> list[dict[str, Any]]:
        client = KalshiClient(auth=KalshiAuth.from_env(), demo=False)
        try:
            # register_full=True: publish ALL open events' ladders into the scoring
            # cache (P1a coherent-partition coverage) — NOT just the capped soonest
            # ladder returned here for trading.
            return await scan_crypto_bracket_markets(
                client, assets, spot, cap_between=cap_between, register_full=True
            )
        finally:
            close = getattr(client, "close", None)
            if close is not None:
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    pass

    try:
        markets = asyncio.run(_run())
    except Exception:  # noqa: BLE001
        logger.warning("crypto scan_and_register failed", exc_info=True)
        return []
    # scan_crypto_bracket_markets(register_full=True) ALREADY published the full
    # multi-event ladder to the scoring cache; do NOT re-register the capped trade
    # ladder here — that would shrink the cache back to the soonest event and
    # re-break coherent scoring for every other open event (the bug this fixes).
    return [m["ticker"] for m in markets if m.get("ticker")]
