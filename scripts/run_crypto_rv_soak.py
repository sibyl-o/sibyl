"""Phase-C shadow-proof soak daemon: paper-only, evaluates every live crypto
scalar-bracket event under BOTH the v18 and lognormal densities via the
Phase-C taker rule chain, simulates conservative fills, tracks positions to
settlement, and logs every FULLY-RESOLVED decision to a JSONL ledger.

SETTLEMENT-FIRST DESIGN: ledger.jsonl is append-only, so a SoakEvent row is
written exactly once, fully populated -- traded=True rows are written only at
settlement (settle_expired_positions), never at decision time; traded=False
(skip) rows are complete as-is and logged immediately
(evaluate_and_open_positions). See this task's plan entry for the full
rationale -- a decision-time write for a still-open trade has nowhere to
record the eventual outcome under an append-only ledger.

Read-only against Kalshi (get_events/get_markets) -- NEVER places an order.
See docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md Phase C for
the full spec this implements.

Usage:
    # Long-lived daemon (systemd sibyl-crypto-rv-soak.service):
    python scripts/run_crypto_rv_soak.py --run

    # One-shot scoring report against the accumulated ledger:
    python scripts/run_crypto_rv_soak.py --score
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

# The two density variants, as the exact Literal the ledger/settlement dataclasses
# require — annotating the loop tuple keeps mypy's Literal narrowing across the
# variant loop (a bare ("v18", ...) tuple infers `str`, which the SoakEvent/
# OpenLeg/evaluate_bracket Literal params reject).
_DensityVariant = Literal["v18", "lognormal"]

logger = logging.getLogger(__name__)

DEFAULT_LEDGER_PATH = Path("data/research/crypto_rv_soak_events.jsonl")
DEFAULT_OPEN_LEGS_PATH = Path("data/research/crypto_rv_soak_open_legs.json")  # beside the ledger
DEFAULT_POLL_INTERVAL_S = 900.0  # 15 min -- comfortably ahead of hourly-bracket cadence
DEFAULT_ASSETS = ("BTC", "ETH")
# Bar cadence the spot/vol/log-return context is built from. HOURLY, because
# that is the cadence of the Kalshi scalar brackets being priced -- the daemon
# previously took CryptoPriceService's "1d" DEFAULT and priced hourly brackets
# off a mid-day PARTIAL daily bar.
DEFAULT_PRICE_INTERVAL = "1h"
# Abstain when the newest bar is older than this many price intervals. The soak
# polls every 15 min against 1h bars, so 3 tolerates a missed ingest cycle while
# still refusing anything that has genuinely stopped moving.
MAX_SPOT_STALE_INTERVALS = 3.0
DEFAULT_BANKROLL_CENTS = 10_000  # $100 paper bankroll, matching live_crypto.toml's real-money cap


def _asset_of_event(event_ticker: str) -> str:
    """Asset from an event ticker: KXBTCD (daily) and KXBTC (hourly) both -> BTC,
    KXETH(D) -> ETH, etc. Panel-review fix: settle and discover previously derived
    the asset two DIFFERENT ways (raw string-strip vs series prefix), which agree
    for the current whitelist but would silently key the cooldown/AS trackers under
    different assets if they ever diverged. Both paths now call THIS one function.
    The trailing-``D`` daily suffix strip is safe because the Kalshi crypto series
    are a fixed whitelist (KXBTC/KXBTCD/KXETH)."""
    return event_ticker.split("-")[0].removeprefix("KX").removesuffix("D")


async def settle_expired_positions(
    *, client: Any, state: Any, ledger_path: Path, now: datetime, now_monotonic: float
) -> int:
    """Resolve every open position past its expiry against Kalshi's own
    settlement result; write ONE complete ledger row per settled leg. Returns
    the number settled (0 if Kalshi hasn't posted a result yet -- left open
    for the next cycle to retry, never guessed).

    ``now`` (wall-clock) drives expiry comparison + settled_at stamping;
    ``now_monotonic`` (loop.time(), the SAME clock ``evaluate_bracket`` checks
    the cooldown in) drives the CooldownTracker record. These MUST NOT be
    conflated: recording the cooldown with a wall-clock epoch (~1.75e9) while
    it is later checked against a monotonic clock (~1e5) would make
    ``in_cooldown`` read True forever, freezing the symbol for the whole soak.
    """
    from sibyl.trading.crypto_rv_overlay.ledger import SoakEvent, append_soak_event
    from sibyl.trading.crypto_rv_overlay.settlement import event_pnl_cents, settle_leg

    n_settled = 0
    for (event_ticker, variant), leg in state.open_legs_past_expiry(now):
        markets = await client.get_markets(event_ticker=event_ticker)
        market = next((m for m in markets if m["ticker"] == leg.contract_id), None)
        result = market.get("result") if market else None
        if result not in ("yes", "no"):
            continue  # not yet resolved on Kalshi's side -- retry next cycle

        settled = settle_leg(leg, outcome_yes=(result == "yes"), settled_at=now)
        pnl = event_pnl_cents([settled])
        edge_agreed = (leg.side == "yes" and result == "yes") or (
            leg.side == "no" and result == "no"
        )
        asset = _asset_of_event(event_ticker)
        state.cooldown_tracker(asset).record_settlement(
            edge_agreed=edge_agreed, now_monotonic=now_monotonic
        )

        row = SoakEvent(
            event_ticker=event_ticker,
            density_variant=variant,
            cycle_id=f"settle-{now.isoformat()}",
            traded=True,
            side=leg.side,
            entry_price_cents=leg.entry_price_cents,
            n_contracts=leg.n_contracts,
            fee_cents=leg.fee_cents,
            picked_off=leg.picked_off,
            as_halted=state.as_tracker(asset).halted,
            skip_reason=None,
            opened_at=leg.opened_at.isoformat(),
            settled_at=now.isoformat(),
            outcome_yes=settled.outcome_yes,
            event_pnl_cents=float(pnl),
        )
        append_soak_event(ledger_path, row)
        state.mark_closed(event_ticker, variant)
        n_settled += 1

    return n_settled


# Touch snapshot: ((bid_price, bid_qty) | None, (ask_price, ask_qty) | None),
# or None when the orderbook itself was unavailable.
_TouchSnap = tuple[tuple[int, int] | None, tuple[int, int] | None]


# Memoized snapshot states: a real snapshot, "unavailable" (transport error),
# or "schema_invalid" (book fetched but unparseable — a Kalshi API regression
# must not masquerade as a transient outage in the durable ledger; panel
# backfill 2026-08-06).
_SNAP_UNAVAILABLE = "unavailable"
_SNAP_SCHEMA_INVALID = "schema_invalid"


async def _touch_snapshot(client: Any, ticker: str) -> _TouchSnap | str:
    """Both touch levels from ONE orderbook fetch, or a distinct failure token.

    The caller memoizes the result — INCLUDING failures — per ticker per cycle,
    so the two density variants always share the same snapshot (or the same
    outage): v18 evaluates first, and an uncached transient failure would make
    liquidity availability asymmetric between the arms of the pre-registered
    comparison (panel 2026-08-06). Taking YES crosses to the best YES ask
    (resting NO orders); taking NO consumes the best YES bid.
    """
    try:
        book = await client.get_orderbook(ticker)
    except Exception:
        logger.warning("rv-soak: orderbook fetch failed for %s", ticker, exc_info=True)
        return _SNAP_UNAVAILABLE
    try:
        bid = book.yes_bids[0] if book.yes_bids else None
        ask = book.yes_asks[0] if book.yes_asks else None
        return (
            (int(bid.price_cents), int(bid.quantity)) if bid else None,
            (int(ask.price_cents), int(ask.quantity)) if ask else None,
        )
    except Exception:
        logger.warning("rv-soak: orderbook SCHEMA invalid for %s", ticker, exc_info=True)
        return _SNAP_SCHEMA_INVALID


async def _requote(
    client: Any,
    market: dict[str, Any],
    ticker: str,
    touch_snaps: dict[str, _TouchSnap | str],
) -> tuple[int, int] | str:
    """The fresh (yes_bid, yes_ask) Phase A confirms a pending fill against, or a skip reason.

    With a client wired (the daemon), the BOOK touch: the same memoized per-cycle snapshot
    Phase B prices and sizes from, so a proposal and its confirmation read ONE price
    source (#2473 PR-1, F1). Confirming book-priced proposals against the listing's
    legacy-converted quote invented pickoffs, hid adverse moves and filled up to 2c off.
    Without a client (offline), the market dict, which is then what Phase B used too.
    """
    if client is None:
        return int(market["yes_bid"]), int(market["yes_ask"])
    if ticker not in touch_snaps:
        touch_snaps[ticker] = await _touch_snapshot(client, ticker)
    snap = touch_snaps[ticker]
    if snap == _SNAP_UNAVAILABLE:
        return "pending_touch_unavailable"
    if snap == _SNAP_SCHEMA_INVALID:
        return "pending_touch_schema_invalid"
    assert not isinstance(snap, str)
    bid, ask = snap
    if bid is None or ask is None:
        return "pending_one_sided_touch"
    return bid[0], ask[0]


async def evaluate_and_open_positions(
    *,
    markets_by_event: dict[str, list[dict[str, Any]]],
    asset_of_event: dict[str, str],
    tte_of_event: dict[str, float],
    asset_contexts: dict[str, Any],  # asset -> AssetContext (spot/vol/log_return)
    v18_density: dict[str, Any] | None,
    state: Any,  # SamplerState
    ledger_path: Path,
    now: datetime,
    now_monotonic: float,
    client: Any | None = None,  # WS-1d: orderbook source for the depth producer
) -> tuple[int, int]:
    """Two-phase per cycle -- the cross-cycle anti-pickoff guard.

    PHASE A (confirm): every ``PendingFill`` carried on ``state`` from the
    PREVIOUS cycle is confirmed against THIS cycle's fresh quote for the same
    contract (``fills.confirm_fill``) -- the guard that makes ``picked_off``
    non-trivial: a quote that moved against us since the propose cycle fills
    at the moved price with ``picked_off=True`` instead of silently filling at
    the stale, favorable price. A crossed requote does not fill at all. If the
    contract's event is no longer live this cycle, the pending fill is logged
    as gone rather than guessed at. Every pending fill is cleared after
    handling, whatever the outcome.

    PHASE B (propose): every (event, bracket) with NO open position AND NO
    pending fill is evaluated under both density variants. A skip is logged
    immediately (complete as-is). A trade proposes a fill (``fills.
    propose_fill``) and stores the ``PendingFill`` on ``state`` for Phase A to
    confirm NEXT cycle -- it is deliberately NOT confirmed in the same cycle
    it was proposed (that back-to-back call against the identical quote is
    the bug this two-phase split fixes: ``confirm_fill``'s "moved against us"
    check can never be True against the quote it was just proposed from).

    Pending fills are intentionally NOT persisted to the open-legs sidecar
    (see ``SamplerState``'s docstring): a restart simply drops any in-flight
    proposal and the bracket -- having no open position and no pending fill
    -- is re-evaluated and re-proposed next cycle. Losing a pending fill
    writes no ledger row at all (neither traded nor skipped), so it
    introduces no asymmetric bias, unlike a lost OPEN leg.

    Returns (n_opened, n_logged) -- ``n_opened`` now counts Phase-A opens
    (a Phase-B propose does not open anything in the same cycle).

    Feeds each asset's AS-state tracker with the cycle's log_return BEFORE
    evaluating brackets, so a fresh jump halts the symbol for THIS cycle too.
    """
    from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
    from sibyl.trading.crypto_rv_overlay.fills import confirm_fill, propose_fill
    from sibyl.trading.crypto_rv_overlay.ledger import SoakEvent, append_soak_event
    from sibyl.trading.crypto_rv_overlay.sampler import ZERO_SIZE_REASON, evaluate_bracket
    from sibyl.trading.crypto_rv_overlay.settlement import OpenLeg

    for asset, ctx in asset_contexts.items():
        state.as_tracker(asset).observe(ctx.log_return, now_monotonic=now_monotonic)

    n_opened = 0
    n_logged = 0
    # WS-1d: per-cycle touch-snapshot memo (ticker → snapshot-or-None). Failures
    # are cached too, so both density variants see the same book or the same
    # outage — never one arm retrying its way past the other's failure.
    touch_snaps: dict[str, _TouchSnap | str] = {}

    def _log_skip(
        event_ticker: str,
        variant: _DensityVariant,
        asset: str,
        reason: str,
        *,
        spread_cents: int | None = None,
        net_edge_cents: int | None = None,
    ) -> None:
        """One complete traded=False row + the n_logged bump. Panel-review fix
        (#5): fill-stage rejections (depth gate, crossed requote, sub-contract
        stake) were previously silent `continue`s, so the soak couldn't tell 'no
        edge' from 'wanted to trade but couldn't fill' — a key input for the
        live-trading GO decision. The increment lives HERE (re-review polish) so a
        future skip caller can't log a row and forget to count it.

        ``spread_cents``/``net_edge_cents`` (2026-08-13) carry the decision's
        measured quantities so the ledger can answer HOW CLOSE a gate came —
        without them 3 weeks of all-skip soak couldn't distinguish a too-tight
        book from a too-wide one, or a 5c edge miss from a 0.5c one."""
        nonlocal n_logged
        append_soak_event(
            ledger_path,
            SoakEvent(
                event_ticker=event_ticker,
                density_variant=variant,
                cycle_id=now.isoformat(),
                traded=False,
                side=None,
                entry_price_cents=None,
                n_contracts=None,
                fee_cents=None,
                picked_off=False,
                as_halted=state.as_tracker(asset).halted,
                skip_reason=reason,
                opened_at=None,
                settled_at=None,
                outcome_yes=None,
                event_pnl_cents=None,
                spread_cents=spread_cents,
                net_edge_cents=net_edge_cents,
            ),
        )
        n_logged += 1

    # PHASE A -- confirm pending fills carried from the previous cycle.
    # handled_this_cycle records EVERY (event_ticker, variant) Phase A takes
    # an action on (opened, fill_crossed_requote, or pending_event_gone) --
    # Phase A's row is the complete decision record for that bracket-cycle,
    # so Phase B below must not re-evaluate it and log a SECOND row for the
    # same (event, variant, cycle) key (that double-log broke the soak's
    # paired stats, which pair on that key). The suppression doubles as a
    # one-cycle post-pickoff cooldown for that bracket.
    handled_this_cycle: set[tuple[str, str]] = set()
    for (event_ticker, variant), pending in state.pending_items():
        handled_this_cycle.add((event_ticker, variant))
        asset = asset_of_event.get(event_ticker, "BTC")
        markets = markets_by_event.get(event_ticker)
        market = (
            next((m for m in markets if m["ticker"] == pending.contract_id), None)
            if markets is not None
            else None
        )
        requote = (
            await _requote(client, market, pending.contract_id, touch_snaps)
            if market is not None
            else None
        )
        if market is None:
            # Event/contract no longer live this cycle -- don't guess at a
            # requote that doesn't exist.
            _log_skip(event_ticker, variant, asset, "pending_event_gone")
        elif isinstance(requote, str):
            # The book touch to confirm against is unavailable, unreadable or
            # one-sided: never confirm against a different price source (#2473, F1).
            _log_skip(event_ticker, variant, asset, requote)
        else:
            assert requote is not None
            fresh_bid, fresh_ask = requote
            fill = confirm_fill(pending, requote_bid_cents=fresh_bid, requote_ask_cents=fresh_ask)
            if not fill.filled or fill.fill_price_cents is None:
                _log_skip(event_ticker, variant, asset, "fill_crossed_requote")
            else:
                # n_contracts is the exact PROPOSE-time value the PendingFill
                # was minted with (fills.PendingFill.requested_contracts) --
                # not recomputed here, so this is byte-identical to the
                # propose-time size/price math by construction, not by
                # implicit coupling. Fees are computed off the ACTUAL fill
                # price (which may be the moved, picked-off price), not the
                # original quote price.
                # Kalshi's taker fee is ceil(0.07*C*P*(1-P)) on the ORDER
                # aggregate (ADR-027 states the rounding-up twice). The
                # inlined round()-per-contract copy that used to live here
                # booked EXACTLY 0c for a fill at <= 7c or >= 93c -- a
                # 90-contract cheap-tail leg opened for free -- and, had it
                # merely been switched to a per-contract ceil, would have
                # over-charged by up to ~2.2x in the same band. Pass the ORDER
                # quantity so the ceiling lands once, on the aggregate.
                n_contracts = pending.requested_contracts
                fee_cents = kalshi_fee_cents(fill.fill_price_cents, n_contracts)
                expiry_raw = market.get("expiry")
                expiry = (
                    datetime.fromisoformat(str(expiry_raw).replace("Z", "+00:00"))
                    if expiry_raw
                    else now
                )
                leg = OpenLeg(
                    contract_id=pending.contract_id,
                    event_ticker=event_ticker,
                    side=pending.side,
                    entry_price_cents=fill.fill_price_cents,
                    n_contracts=n_contracts,
                    fee_cents=fee_cents,
                    density_variant=variant,
                    opened_at=now,
                    expiry=expiry,
                    picked_off=fill.picked_off,
                )
                state.mark_open(event_ticker, variant, leg)
                n_opened += 1
        state.clear_pending(event_ticker, variant)  # always, whatever the outcome

    # PHASE B -- propose fills for brackets with no open position and no
    # pending fill. Never confirmed in this same cycle -- Phase A confirms it
    # against a FRESH quote next cycle.
    for event_ticker, markets in markets_by_event.items():
        asset = asset_of_event.get(event_ticker, "BTC")
        ctx = asset_contexts.get(asset)
        if ctx is None:
            continue
        tte = tte_of_event.get(event_ticker)
        if tte is None or tte <= 0:
            continue

        for market in markets:
            _variants: tuple[tuple[_DensityVariant, dict[str, Any] | None], ...] = (
                ("v18", v18_density),
                ("lognormal", None),
            )
            for variant, v18_arg in _variants:
                if (
                    (event_ticker, variant) in handled_this_cycle
                    or state.has_open_position(event_ticker, variant)
                    or state.has_pending_fill(event_ticker, variant)
                ):
                    # rule 7 (no pyramiding) / at-most-one-proposal-per-cycle
                    # (restores the serialization the old single-cycle
                    # mark_open gave for free -- two brackets of the SAME
                    # (event, variant) must not both propose in one cycle).
                    # handled_this_cycle additionally suppresses a Phase-A-
                    # handled bracket from being re-evaluated (and re-logged)
                    # in this same cycle's Phase B -- see the Phase A comment.
                    continue

                decision = evaluate_bracket(
                    market,
                    spot=ctx.spot,
                    vol=ctx.vol,
                    tte=tte,
                    v18=v18_arg,
                    density_variant=variant,
                    state=state,
                    now=now,
                    now_monotonic=now_monotonic,
                    asset=asset,
                )

                # WS-1d pre-step (2026-08-06): ``visible_depth_contracts`` had NO
                # producer — Kalshi's get_markets never returns it, the sizing
                # rule's .get(..., 0) default zeroed the depth cap, and EVERY
                # event that cleared the quality gates died at
                # zero_size_after_bounds (12,017 of 2,575,692; traded=0 for the
                # soak's entire life, by construction). Fetch the real touch
                # depth lazily — only for these near-misses (~9/cycle), never
                # the full scan — and re-evaluate (evaluate_bracket is read-only
                # over ``state``; the second call is side-effect-free).
                # Panel hardening (gemini+openai, 2026-08-06): ONE snapshot per
                # ticker per cycle memoized INCLUDING failures (both variants
                # share fate — v18 runs first, an uncached transient would bias
                # arm availability); the decision is RE-MADE at the book's touch, price
                # and size (#2473 PR-1 P2: the listing's legacy-converted quote is never
                # compared with the book); the per-SIDE depth goes into a COPY of
                # the market dict — a side-blind shared key would hand variant B
                # the wrong side's liquidity when the densities pick opposite
                # sides. Distinct durable skip reasons so a ledger-only analysis
                # can tell an outage from genuine illiquidity (the diagnostic
                # blindness that delayed THIS root cause).
                eval_market = market
                if (
                    client is not None
                    and not decision.should_trade
                    and decision.reason == ZERO_SIZE_REASON
                    and "visible_depth_contracts" not in market
                ):
                    # Defensive (panel backfill): a zero-size decision always
                    # carries a real side (Rule 1 precedes sizing), but a
                    # non-yes/no value must never silently map to bid depth.
                    if decision.side not in ("yes", "no"):
                        _log_skip(event_ticker, variant, asset, "side_indeterminate")
                        continue
                    _ticker = str(market["ticker"])
                    if _ticker not in touch_snaps:
                        touch_snaps[_ticker] = await _touch_snapshot(client, _ticker)
                    snap = touch_snaps[_ticker]
                    if snap == _SNAP_UNAVAILABLE:
                        _log_skip(event_ticker, variant, asset, "orderbook_unavailable")
                        continue
                    if snap == _SNAP_SCHEMA_INVALID:
                        _log_skip(event_ticker, variant, asset, "touch_schema_invalid")
                        continue
                    _bid_level, _ask_level = snap
                    _level = _ask_level if decision.side == "yes" else _bid_level
                    if _level is None or _level[1] <= 0:
                        _log_skip(event_ticker, variant, asset, "empty_touch_depth")
                        continue
                    if _bid_level is None or _ask_level is None:
                        # The re-evaluation prices from the book alone; a one-sided book
                        # has no spread to read (#2473 PR-1, P2).
                        _log_skip(event_ticker, variant, asset, "one_sided_touch")
                        continue
                    # PRICE AND SIZE FROM THE BOOK TOUCH ALONE (#2473 PR-1, P2). The listing's
                    # prices keep a legacy conversion until weather v3 look-1, so comparing
                    # them with the exact book let a 1c adverse move pass (28/29 and 56/57
                    # read the same there). The decision is re-made at the venue's touch.
                    eval_market = {
                        **market,
                        "yes_bid": _bid_level[0],
                        "yes_ask": _ask_level[0],
                        "visible_depth_contracts": _level[1],
                    }
                    decision = evaluate_bracket(
                        eval_market,
                        spot=ctx.spot,
                        vol=ctx.vol,
                        tte=tte,
                        v18=v18_arg,
                        density_variant=variant,
                        state=state,
                        now=now,
                        now_monotonic=now_monotonic,
                        asset=asset,
                    )

                if not decision.should_trade:
                    _log_skip(
                        event_ticker,
                        variant,
                        asset,
                        decision.reason,
                        spread_cents=decision.spread_cents,
                        net_edge_cents=decision.net_edge_cents,
                    )
                    continue

                assert decision.side is not None and decision.size_cents is not None
                bid_cents, ask_cents = int(eval_market["yes_bid"]), int(eval_market["yes_ask"])
                price_cents = ask_cents if decision.side == "yes" else (100 - bid_cents)
                # Panel-review fix (#1): NO `max(1, ...)`. A sub-contract stake
                # (Kelly/depth cap prescribes < 1 whole contract) must SKIP, not
                # get force-rounded up to 1 contract — that overran the 0.25x-depth
                # cap and the Kelly budget on illiquid brackets (up to 100% of the
                # book), biasing the soak's absolute P&L.
                n_contracts = decision.size_cents // max(price_cents, 1)
                if n_contracts < 1:
                    _log_skip(
                        event_ticker,
                        variant,
                        asset,
                        "sub_contract_size",
                        spread_cents=decision.spread_cents,
                        net_edge_cents=decision.net_edge_cents,
                    )
                    continue
                depth = int(eval_market.get("visible_depth_contracts", 0))

                pending = propose_fill(
                    contract_id=eval_market["ticker"],
                    side=decision.side,
                    bid_cents=bid_cents,
                    ask_cents=ask_cents,
                    size_cents=decision.size_cents,
                    visible_depth_contracts=depth,
                    requested_contracts=n_contracts,
                    now_monotonic=now_monotonic,
                )
                if pending is None:
                    _log_skip(
                        event_ticker,
                        variant,
                        asset,
                        "depth_gate_rejected",
                        spread_cents=decision.spread_cents,
                        net_edge_cents=decision.net_edge_cents,
                    )
                    continue

                state.mark_pending(event_ticker, variant, pending)
                # Do NOT confirm this cycle -- Phase A confirms it next cycle
                # against a fresh requote.

    return n_opened, n_logged


def print_verdict(ledger_path: Path) -> None:
    from sibyl.trading.crypto_rv_overlay.ledger import load_soak_events
    from sibyl.trading.crypto_rv_overlay.paired_stats import (
        compute_paired_comparison,
        evaluate_stop_go,
    )

    events = load_soak_events(ledger_path)
    result = compute_paired_comparison(events)
    verdict = evaluate_stop_go(result, n=result.n_v18)
    print(
        f"n_v18={result.n_v18} n_paired={result.n_paired} "
        f"v18_mean_pnl_cents={result.v18_mean_pnl_cents:.1f} "
        f"paired_mean_delta_cents={result.paired_mean_delta_cents} "
        f"as_rate={result.as_rate:.2%} picked_off_rate={result.picked_off_rate:.2%} "
        f"(pooled: as={result.as_rate_pooled:.2%} pickoff={result.picked_off_rate_pooled:.2%}) "
        f"verdict={verdict}"
    )


def _build_price_service(interval: str = DEFAULT_PRICE_INTERVAL) -> Any:
    """The soak's CryptoPriceService, wired to actually move.

    Both arguments are load-bearing and were both MISSING (the daemon built
    ``CryptoPriceService(CryptoDataStore())``):

    * ``fetcher`` — without it ``refresh()`` cannot ingest a bar in-process, so
      the soak served whatever the parquet happened to hold at startup for its
      entire (>=14d) lifetime. ``log_return`` — the JumpZTracker /
      AsStateTracker input — became a single constant replayed forever, so the
      jump and AS-state gates never saw a new observation.
    * ``interval`` — defaults to ``"1d"`` in CryptoPriceService, so hourly
      Kalshi scalar brackets were priced off a daily bar whose trailing row is
      a mid-day PARTIAL.

    This contaminated the pre-registered ADR-023 Phase-C GO/NO-GO that gates a
    production density flag, which is why it is wired explicitly here rather
    than left to defaults.
    """
    from sibyl.domains.crypto.data.fetcher import CryptoDataFetcher
    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.crypto.data.store import CryptoDataStore

    return CryptoPriceService(CryptoDataStore(), fetcher=CryptoDataFetcher(), interval=interval)


async def _discover_and_snapshot(
    client: Any, price_service: Any
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str], dict[str, float], dict[str, Any]]:
    """Live discovery + snapshot for one cycle: enumerate events across
    KXBTC/KXETH/KXBTCD, fetch each event's live markets, refresh spot/vol per
    asset. Isolated from the two pure-ish halves above so their evaluation
    logic (tested with plain dicts) never needs a live client."""
    from sibyl.domains.crypto.market_scanner import CRYPTO_SERIES
    from sibyl.trading.crypto_rv_overlay.market_context import refresh_asset_context

    markets_by_event: dict[str, list[dict[str, Any]]] = {}
    asset_of_event: dict[str, str] = {}
    tte_of_event: dict[str, float] = {}
    now = datetime.now(UTC)

    for series in CRYPTO_SERIES:
        events = await client.get_events(series_ticker=series, status="open")
        for ev in events:
            event_ticker = ev["event_ticker"]
            markets = await client.get_markets(event_ticker=event_ticker)
            if not markets:
                continue
            markets_by_event[event_ticker] = markets
            # Same derivation the settle path uses (panel-review fix — one helper).
            asset_of_event[event_ticker] = _asset_of_event(event_ticker)
            expiry_raw = markets[0].get("expiry")
            if expiry_raw:
                try:
                    expiry = datetime.fromisoformat(str(expiry_raw).replace("Z", "+00:00"))
                    tte_of_event[event_ticker] = max(
                        0.0, (expiry - now).total_seconds() / (365 * 86400)
                    )
                except ValueError:
                    continue

    asset_contexts: dict[str, Any] = {}
    for asset in DEFAULT_ASSETS:
        ctx = await refresh_asset_context(price_service, asset)
        if ctx is None:
            continue
        # STALENESS ASSERTION. refresh_asset_context happily returns a context
        # built from the last close no matter how old it is, so a frozen /
        # lagging parquet is indistinguishable from a live one downstream.
        # Abstain here instead: an asset absent from asset_contexts is skipped
        # by evaluate_and_open_positions' `ctx is None` branch, so no bracket
        # of that asset is evaluated, no ledger row is written, and no stale
        # observation is fed to the AS-state tracker. Abstaining costs the soak
        # a cycle of samples; serving a stale spot costs it its validity.
        if price_service.spot_is_stale(asset, max_intervals=MAX_SPOT_STALE_INTERVALS):
            age = price_service.newest_bar_age_seconds(asset)
            logger.warning(
                "crypto_rv_soak: ABSTAINING on %s — newest bar is %s old (limit %.0f x %s "
                "intervals); refusing to price brackets off a stale spot",
                asset,
                f"{age:.0f}s" if age is not None else "unknown age",
                MAX_SPOT_STALE_INTERVALS,
                getattr(price_service, "_interval", "?"),
            )
            continue
        asset_contexts[asset] = ctx

    return markets_by_event, asset_of_event, tte_of_event, asset_contexts


async def _daemon_loop(
    *,
    ledger_path: Path,
    poll_interval_s: float,
    open_legs_path: Path,
    price_interval: str = DEFAULT_PRICE_INTERVAL,
) -> None:
    from sibyl.domains.crypto.density_v18 import load_v18_density
    from sibyl.exchanges.kalshi.auth import KalshiAuth
    from sibyl.exchanges.kalshi.client import KalshiClient
    from sibyl.trading.crypto_rv_overlay.sampler import SamplerState

    auth = KalshiAuth.from_env()
    client = KalshiClient(auth)
    price_service = _build_price_service(price_interval)
    v18_density = load_v18_density("models/crypto_v18")
    state = SamplerState(bankroll_cents=DEFAULT_BANKROLL_CENTS, open_legs_path=open_legs_path)
    # Recover any traded-but-unsettled legs from a prior process's sidecar --
    # otherwise a Restart=on-failure silently drops in-flight positions while
    # their skip rows are already durable, biasing the soak's paired PnL.
    state.rehydrate()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    cycle_n = 0
    while not stop.is_set():
        cycle_n += 1
        try:
            now = datetime.now(UTC)
            mono = loop.time()  # single monotonic stamp for BOTH settle + evaluate this cycle
            n_settled = await settle_expired_positions(
                client=client,
                state=state,
                ledger_path=ledger_path,
                now=now,
                now_monotonic=mono,
            )
            (
                markets_by_event,
                asset_of_event,
                tte_of_event,
                asset_contexts,
            ) = await _discover_and_snapshot(client, price_service)
            n_opened, n_logged = await evaluate_and_open_positions(
                markets_by_event=markets_by_event,
                asset_of_event=asset_of_event,
                tte_of_event=tte_of_event,
                asset_contexts=asset_contexts,
                v18_density=v18_density,
                state=state,
                ledger_path=ledger_path,
                now=now,
                now_monotonic=mono,
                client=client,
            )
            logger.info(
                "crypto_rv_soak cycle-%06d: settled=%d opened=%d skips_logged=%d",
                cycle_n,
                n_settled,
                n_opened,
                n_logged,
            )
        except Exception:  # noqa: BLE001 — one bad cycle must not kill the soak daemon
            logger.warning("crypto_rv_soak cycle-%06d: cycle failed", cycle_n, exc_info=True)

        try:
            await asyncio.wait_for(stop.wait(), timeout=poll_interval_s)
        except TimeoutError:
            pass

    await client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase-C crypto RV overlay shadow-proof soak")
    parser.add_argument("--run", action="store_true", help="Run the long-lived soak daemon")
    parser.add_argument(
        "--score", action="store_true", help="Print the current paired-stats verdict"
    )
    parser.add_argument("--ledger-path", default=str(DEFAULT_LEDGER_PATH))
    parser.add_argument("--open-legs-path", default=str(DEFAULT_OPEN_LEGS_PATH))
    parser.add_argument("--poll-interval-s", type=float, default=DEFAULT_POLL_INTERVAL_S)
    parser.add_argument(
        "--price-interval",
        default=DEFAULT_PRICE_INTERVAL,
        help="OHLCV bar interval the spot/vol context is built from (default: 1h)",
    )
    args = parser.parse_args(argv)

    ledger_path = Path(args.ledger_path)
    open_legs_path = Path(args.open_legs_path)
    if args.score:
        print_verdict(ledger_path)
        return 0
    if args.run:
        logging.basicConfig(level=logging.INFO)
        asyncio.run(
            _daemon_loop(
                ledger_path=ledger_path,
                poll_interval_s=args.poll_interval_s,
                open_legs_path=open_legs_path,
                price_interval=args.price_interval,
            )
        )
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
