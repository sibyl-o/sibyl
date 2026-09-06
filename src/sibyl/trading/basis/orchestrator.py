"""src/sibyl/trading/basis/orchestrator.py — fail-closed basis-harvest cycle runner.

This is the last composing layer of the ADR-022 cash-and-carry basis sleeve: it
wires the pure planner (Task 5), the paper fill engine (Task 6), the IBKR
delayed-quote adapter (Task 7), and the isolated paper ledger (Task 8) into one
``run_once`` cycle, and pushes the measurement rail (per-strategy PSR series) +
the safety rail (DD flatten/halt, starvation tripwire).

Cycle shape
-----------
0. **Halt gate** — ``is_halted("basis_harvest")`` short-circuits the whole cycle
   BEFORE any I/O (no quote fetch, no ledger read). A halted sleeve does nothing.
1. **Gather (fail-closed)** — futures quotes (IBKR), DTB3 (FRED), then per-root
   the timestamp-matched Kraken spot book + realized-vol sigma + validated BRR.
   Per global-constraints §6, ANY missing/stale hard input (futures quote, Kraken
   book, BRR, DTB3) skips the whole cycle with a reason — no fills, no MTM point.
   Sigma is the one SOFT per-root input: ``None`` (young capture) is passed to the
   planner, which skips that root with ``no_sigma_data`` rather than the cycle.
2. **Plan** — ``plan_basis_orders`` (pure) decides one action per root.
3. **Execute** — OPEN/CLOSE/ROLL go through ``fill_pair`` → ``ledger.apply_fill``.
   CLOSE first records a settled round-trip (capture ratio) from the still-held
   position, THEN removes it.
4. **DD flatten/halt** — when the observed drawdown from peak breaches the
   pre-registered flatten tier (10%), the planner has already emitted CLOSEs; the
   orchestrator then latches the kill-switch halt file + pages a critical webhook.
5. **Measure** — once per UTC day (first successful cycle), mark-to-market + a
   probabilistic-Sharpe series point (vs the daily T-bill benchmark) into
   ``model_performance_series`` (sim identity ``basis_harvest_paper_book:sim``).
6. **Starvation tripwire** — a warning webhook when no cycle has succeeded in 24h.

Money is integer cents throughout; the only float→int conversions use RHAFZ via
``margin._round_half_away`` (the house convention — never banker's ``round()``).

Time
----
``now`` is ALWAYS tz-aware UTC (default ``datetime.now(UTC)``). A naive ``now`` is
unsupported: the ledger fail-louds on naive/aware arithmetic. Note ``now`` (the
cycle-logic clock: MTM/DD/PSR/starvation) is distinct from each quote's
``quote_ts`` (the market-data clock the IBKR adapter stamps): the Kraken spot leg
is matched to ``quote_ts − 15 min`` (the delayed-feed offset), never to ``now``.
"""

from __future__ import annotations

import logging
import math
import statistics
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from sibyl.domains.crypto.data.bar_aggregators import Trade
from sibyl.domains.crypto.data.lob_store import (
    CAPTURE_SYMBOLS,
    DEFAULT_CAPTURE_DIR,
    read_book_at,
    read_latest_book,
    read_recent_trades,
)
from sibyl.domains.crypto.data.macro_fetcher import MacroFetcher
from sibyl.monitoring.paper_state_db import PaperTradingStateDB
from sibyl.monitoring.scoreboard import ScoreboardConfig, persist_strategy_series_point
from sibyl.monitoring.strategy_kill_switch import halt_file, is_halted
from sibyl.monitoring.webhooks import WebhookNotifier
from sibyl.research.strategy_tournament import probabilistic_sharpe_ratio
from sibyl.trading.basis.brr import fetch_brr, validate_brr
from sibyl.trading.basis.config import BasisHarvestConfig, load_basis_config
from sibyl.trading.basis.fills import fill_pair
from sibyl.trading.basis.ibkr_data import RawFuturesQuote, fetch_quotes
from sibyl.trading.basis.ledger import BasisLedger, _ensure_utc
from sibyl.trading.basis.margin import _round_half_away, im_fraction
from sibyl.trading.basis.margin import stressed_headroom_cents as _stressed_headroom_cents
from sibyl.trading.basis.math import annualized_basis_bps
from sibyl.trading.basis.planner import (
    BasisAction,
    BasisOrder,
    BasisQuote,
    plan_basis_orders,
)

logger = logging.getLogger(__name__)

_STRATEGY: str = "basis_harvest"
_MODEL_ID: str = "basis_harvest_paper_book"
_MODEL_VERSION: int = 1
_DOMAIN: str = "futures"

#: FRED delayed-feed offset: the IBKR delayed quote is ≈15 min behind live CME,
#: so the Kraken spot leg is matched to ``quote_ts − 15 min``.
_FUTURES_DELAY_MIN: int = 15

#: PSR honesty floor — a series point is refused below this many daily returns
#: (matches the ``min_observations`` passed to ``persist_strategy_series_point``).
_PSR_MIN_OBS: int = 30

#: Root → underlying crypto asset (for the Kraken capture-symbol lookup).
_ROOT_TO_ASSET: dict[str, str] = {"MBT": "BTC", "MET": "ETH"}

#: Root → CF Benchmarks index id. MBT settles on the BRR; MET on the ETH RTI,
#: whose cfbenchmarks page path is /data/indices/ETHUSD_RTI.
_ROOT_TO_BRR_INDEX: dict[str, str] = {"MBT": "BRR", "MET": "ETHUSD_RTI"}

#: CF Benchmarks RTI-type index ids carry this suffix (e.g. ETHUSD_RTI).
_RTI_SUFFIX: str = "_RTI"

#: Dead-man skip classification (FROZEN allowlist). EXPECTED skips — the
#: market-closure / staleness-outside-trading-hours class — do NOT accrue the
#: error-skip streak: CME micros close Fri 5pm→Sun 6pm ET (plus the daily
#: 5–6pm ET pause), during which the delayed feed yields an empty quote list
#: (NaN bid/ask dropped ⇒ ``no_futures_quotes``) or only quotes past
#: ``futures_quote_max_age_s`` (⇒ ``stale_futures_quotes``). Those are the
#: market being SHUT, not the pipeline being broken — without this split the
#: dead-man would false-page ~3 h after every Friday close and re-page hourly
#: all weekend. Every OTHER reason is error-class and accrues: parse/schema
#: failures (``error:``, ``quote_fetch_error:``), API failures
#: (``dtb3_fetch_failed``), and stale data on sources that publish through
#: weekends (``dtb3_stale`` — 7 d budget already spans closures;
#: ``no_fresh_spot_book`` — Kraken trades 24/7; ``brr_stale``/``brr_sanity``
#: — BRR prints daily; ``rti_stale`` — a real-time index). EXPECTED skips
#: HOLD the streak (no increment, no reset): a closed-market cycle is
#: evidence of nothing either way.
_EXPECTED_SKIP_REASONS: frozenset[str] = frozenset(
    {
        "no_futures_quotes",
        "stale_futures_quotes",
    }
)


def _is_error_skip(reason: str) -> bool:
    """True when a skip reason is error-class (accrues the dead-man streak)."""
    return reason not in _EXPECTED_SKIP_REASONS


def _tracking_dev_bps(mid_cents: int, brr_cents: int) -> float:
    """|mid − print| in bps of the print — ONE formula for both index types,
    so the journaled calibration number can never drift from what the RTI and
    RR branches each measure (panel of #1809)."""
    return abs(mid_cents - brr_cents) / brr_cents * 10_000.0


def _brr_max_age_s(index_id: str, config: BasisHarvestConfig) -> float:
    """Per-index HARD staleness budget for ``validate_brr`` (fail-closed).

    RR-type indices (BRR) print once daily at 4 pm London, so the pre-registered
    36 h ``brr_max_age_s`` budget is appropriate there. RTI-type indices
    (ETHUSD_RTI) tick roughly every second — 36 h of staleness on a real-time
    index is meaningless — but the embedded ``__NEXT_DATA__`` page-cache lag is
    UNMEASURED, so the RTI posture is two-tier: past the soft ``rti_max_age_s``
    (1 h default, provisional until a week of observed payload ages is logged)
    the orchestrator only WARNS with the measured age; the cycle fail-closes
    (``rti_stale``) only past ``rti_max_age_hard_s`` (3 h default), which is
    what this function returns. The split keeps a mis-guessed soft budget from
    coupling the healthy BTC leg to the ETH page's cache behavior.
    """
    return config.rti_max_age_hard_s if index_id.endswith(_RTI_SUFFIX) else config.brr_max_age_s


class _SkipCycle(Exception):
    """Internal control-flow signal: a hard input is missing/stale → skip the cycle.

    Carries a machine-readable ``reason`` recorded in the report. Never escapes
    ``run_once`` (caught by its own handler).
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def _sigma_daily_from_trades(trades: Sequence[Trade]) -> float | None:
    """Daily realized vol from a recent public-trade tape, or ``None``.

    Buckets the trades into 1-hour buckets (representative price = the LAST print
    in the bucket), takes consecutive-bucket log-returns, and scales the sample
    stdev by ``√24`` (1-hour → 1-day). Returns ``None`` when the capture is too
    young to be honest: fewer than 4 hourly buckets (⇒ <3 returns) or any
    non-positive price. The planner treats ``None`` as ``no_sigma_data`` (a
    per-root skip), so a young capture never fabricates a vol number.
    """
    if not trades:
        return None
    buckets: dict[int, float] = {}
    for t in sorted(trades, key=lambda x: x.timestamp):
        if t.price <= 0:
            return None
        buckets[int(t.timestamp // 3600.0)] = t.price  # last price in the bucket wins
    if len(buckets) < 4:
        return None
    prices = [buckets[b] for b in sorted(buckets)]
    log_returns = [math.log(cur / prev) for prev, cur in zip(prices, prices[1:], strict=False)]
    if len(log_returns) < 2:
        return None
    return statistics.stdev(log_returns) * math.sqrt(24.0)


def _estimate_stressed_headroom_cents(
    ledger: BasisLedger,
    quote_by_key: dict[tuple[str, date], BasisQuote],
    sigma_daily_by_root: dict[str, float],
    config: BasisHarvestConfig,
    now: datetime,
) -> int:
    """Sleeve-aggregate stressed margin headroom (usable cash − stress×IM).

    IM is APPROXIMATED per held position from the current futures mid (the matched
    quote, else the entry price) × the vol-scaled IM fraction; a missing sigma
    falls back to the pre-registered floor (``im_fraction(0.0)``). This feeds the
    planner's ``margin_utilization_breach`` gate — an approximation is acceptable
    because the gate is a conservative risk tripwire, not a settlement figure.
    """
    im_now = 0
    for root, pos in ledger.positions.items():
        q = quote_by_key.get((root, pos.expiry))
        fut_mid = (
            (q.futures_bid_cents + q.futures_ask_cents) // 2
            if q is not None
            else pos.entry_futures_cents
        )
        notional = _round_half_away(fut_mid * pos.spot_qty_coin)
        sigma = sigma_daily_by_root.get(root)
        frac = im_fraction(
            sigma if sigma is not None else 0.0, floor=config.im_floor_fraction, k=config.im_vol_k
        )
        im_now += _round_half_away(notional * frac)
    return _stressed_headroom_cents(
        ledger.margin,
        im_now_cents=im_now,
        stress_multiplier=config.margin_stress_multiplier,
        now=now,
    )


# ---------------------------------------------------------------------------
# Gather (async, fail-closed)
# ---------------------------------------------------------------------------


async def _resolve_tbill_bps(
    config: BasisHarvestConfig,
    *,
    dtb3_bps: float | None,
    now: datetime,
) -> float:
    """DTB3 3-month T-bill discount rate in bps. Injectable; else fetched from FRED.

    ``dtb3_bps`` bypasses the network entirely (tests + caching). Otherwise the
    latest DTB3 point is fetched; an empty series or a point older than
    ``dtb3_max_age_days`` fail-closes the cycle. FRED reports DTB3 in PERCENT
    (e.g. 4.35), so ``tbill_bps = value × 100``.
    """
    if dtb3_bps is not None:
        return dtb3_bps
    fetcher = MacroFetcher()
    try:
        points = await fetcher.fetch_series("DTB3")
    finally:
        await fetcher.close()
    if not points:
        raise _SkipCycle("dtb3_fetch_failed")
    latest = points[-1]
    ts = (
        latest.timestamp
        if latest.timestamp.tzinfo is not None
        else latest.timestamp.replace(tzinfo=UTC)
    )
    if (now - ts).days > config.dtb3_max_age_days:
        raise _SkipCycle("dtb3_stale")
    return latest.value * 100.0


async def _build_market_snapshot(
    raw_quotes: list[RawFuturesQuote],
    config: BasisHarvestConfig,
    *,
    capture_dir: Path,
    http_get: Callable[[str], Awaitable[str]] | None,
    now: datetime,
) -> tuple[
    list[BasisQuote],
    dict[str, int | None],
    dict[str, int | None],
    dict[str, float],
    dict[str, dict[str, Any]],
]:
    """Assemble planner-ready quotes + per-root BRR/reference-mid + sigma (fail-closed).

    ``ref_spot_mid_by_root`` (2026-08-14 amendment, #1805): the Kraken mid
    measured CONTEMPORANEOUSLY with the root's reference-rate observation —
    for RR-type indices (MBT/BRR) the book at the PRINT's own timestamp
    (``brr.as_of``); for real-time RTI-type (MET) the quote-matched book
    already in hand (the RTI value is current, so that comparison is already
    contemporaneous). ``None`` = no book coverage at the print time — the
    planner fails that root closed (``brr_tracking_unmeasurable``), never the
    whole cycle: it is a historical-coverage gap, not a live-input failure.

    Per root (that has futures quotes and is a configured contract): read the
    timestamp-matched Kraken book (``quote_ts − 15 min``), compute realized-vol
    sigma from the recent trade tape, and fetch+validate the BRR. Any missing
    Kraken book or invalid/stale BRR raises ``_SkipCycle`` (whole cycle). Sigma
    is SOFT: a root whose capture is too young to yield a sigma is simply OMITTED
    from ``sigma_daily_by_root`` (the planner's ``.get(root)`` then reads ``None``
    and skips that root with ``no_sigma_data``). Returns
    ``(basis_quotes, brr_by_root, sigma_daily_by_root)``.

    Staleness: any futures quote whose ``quote_ts`` (wall-clock read time) is older
    than ``config.futures_quote_max_age_s`` vs ``now`` is DROPPED (delayed-feed
    freshness gate). A held root that loses all its quotes this way simply has no
    quote → the planner HOLDs it ``no_quote_data``. If every quote is stale the
    whole cycle skips with ``stale_futures_quotes``.
    """
    fresh = [
        rq
        for rq in raw_quotes
        if (now - _ensure_utc(rq.quote_ts)).total_seconds() <= config.futures_quote_max_age_s
    ]
    if raw_quotes and not fresh:
        raise _SkipCycle("stale_futures_quotes")
    raw_quotes = fresh

    raw_by_root: dict[str, list[RawFuturesQuote]] = {}
    for rq in raw_quotes:
        raw_by_root.setdefault(rq.root, []).append(rq)

    basis_quotes: list[BasisQuote] = []
    brr_by_root: dict[str, int | None] = {}
    ref_spot_mid_by_root: dict[str, int | None] = {}
    sigma_daily_by_root: dict[str, float] = {}
    brr_tracking_by_root: dict[str, dict[str, Any]] = {}

    for root in sorted(raw_by_root):
        if root not in config.contracts:
            logger.warning("basis_harvest: quote for unconfigured root %s — dropped", root)
            continue
        rqs = raw_by_root[root]
        quote_ts = rqs[0].quote_ts
        symbol = CAPTURE_SYMBOLS[_ROOT_TO_ASSET[root]]

        # Kraken spot leg — matched to the delayed futures timestamp (fail-closed).
        book = read_latest_book(
            capture_dir,
            symbol,
            now=quote_ts - timedelta(minutes=_FUTURES_DELAY_MIN),
            max_age_s=config.kraken_match_tolerance_s + _FUTURES_DELAY_MIN * 60,
        )
        if book is None or book.best_bid_cents is None or book.best_ask_cents is None:
            raise _SkipCycle("no_fresh_spot_book")
        spot_bid = book.best_bid_cents
        spot_ask = book.best_ask_cents
        spot_mid = (spot_bid + spot_ask) // 2

        # Realized-vol sigma from the recent trade tape (SOFT — omit when None so
        # the planner reads it as a per-root skip, never a whole-cycle skip).
        trades = read_recent_trades(capture_dir, symbol, now=quote_ts, lookback_s=6 * 3600.0)
        sigma = _sigma_daily_from_trades(trades)
        if sigma is not None:
            sigma_daily_by_root[root] = sigma

        # BRR reference rate — validated before use (never trade blind). The
        # staleness budget is per-index: RR-type keeps brr_max_age_s; RTI-type
        # (real-time tick) is two-tier — WARN past rti_max_age_s, fail-closed
        # skip only past rti_max_age_hard_s, with the distinct skip reason
        # ``rti_stale`` (never the generic ``brr_stale``).
        index_id = _ROOT_TO_BRR_INDEX[root]
        is_rti = index_id.endswith(_RTI_SUFFIX)
        brr = await fetch_brr(index_id=index_id, http_get=http_get)

        # Sanity-check reference: for RR-type (BRR) the correct comparand is
        # the Kraken spot at the PRINT's own timestamp, not the current live
        # mid.  The BRR is a ~1h TWAP ending at 4pm London; live spot can
        # legitimately be >2% away hours later, producing false ``brr_sanity``
        # trips (OPS #2954, streak=10).  Read the contemporaneous book here so
        # the result can be shared with the tracking-gate block below — one
        # read_book_at call, not two.  For RTI-type the index is real-time, so
        # spot_mid (the quote-matched current book) is already contemporaneous.
        print_book = None  # RR-type only; reused by the tracking gate below
        if is_rti:
            sanity_spot_cents: int | None = spot_mid
        else:
            print_book = read_book_at(
                capture_dir,
                symbol,
                at=brr.as_of,
                tolerance_s=config.brr_print_match_tolerance_s,
            )
            if (
                print_book is None
                or print_book.best_bid_cents is None
                or print_book.best_ask_cents is None
            ):
                # No historical book at the print time — sanity check cannot
                # run against a contemporaneous reference (validate_brr accepts
                # None and skips only the sanity check; staleness still runs).
                # The tracking gate will record this root as unmeasurable below.
                logger.warning(
                    "basis_harvest: no Kraken book within %.0fs of %s print time %s — "
                    "sanity check skipped for %s; tracking unmeasurable (fail-closed per root)",
                    config.brr_print_match_tolerance_s,
                    index_id,
                    brr.as_of.isoformat(),
                    root,
                )
                sanity_spot_cents = None
            else:
                sanity_spot_cents = (print_book.best_bid_cents + print_book.best_ask_cents) // 2

        reason = validate_brr(
            brr,
            spot_price_cents=sanity_spot_cents,
            now=now,
            max_age_s=_brr_max_age_s(index_id, config),
            sanity_band=0.02,
        )
        if reason is not None:
            kind = reason.split(":", 1)[0]
            if is_rti and kind == "stale":
                # Journal the full validate_brr reason (it carries the measured
                # age — budget-calibration data) before the short machine reason.
                logger.warning("basis_harvest: %s hard-stale — %s", index_id, reason)
                raise _SkipCycle("rti_stale")
            raise _SkipCycle(f"brr_{kind}")
        if is_rti:
            rti_age_s = (now - brr.as_of).total_seconds()
            if rti_age_s > config.rti_max_age_s:
                logger.warning(
                    "basis_harvest: %s RTI age %.0fs exceeds soft budget %.0fs "
                    "(hard skip at %.0fs) — WARN only; the soft budget is "
                    "provisional until a week of observed payload ages is measured",
                    index_id,
                    rti_age_s,
                    config.rti_max_age_s,
                    config.rti_max_age_hard_s,
                )
        brr_by_root[root] = brr.value_cents

        # Contemporaneous reference mid for the tracking gate (amendment #1805).
        # For RR-type, print_book was already fetched in the sanity-check block
        # above — no second read_book_at call is made here.  RTI-type uses the
        # quote-matched live book (a real-time index is inherently contemporaneous).
        if is_rti:
            ref_spot_mid_by_root[root] = spot_mid
            brr_tracking_by_root[root] = {
                "measurable": True,
                "dev_bps": _tracking_dev_bps(spot_mid, brr.value_cents),
                # RTI is real-time: the reference and the quote-matched book are
                # the same instant by construction; no separate print offset.
                "book_offset_s": 0.0,
            }
        else:
            if (
                print_book is None
                or print_book.best_bid_cents is None
                or print_book.best_ask_cents is None
            ):
                # No print-time book: warning already logged in the sanity-check
                # block above.
                ref_spot_mid_by_root[root] = None
                brr_tracking_by_root[root] = {"measurable": False}
            else:
                ref_mid = (print_book.best_bid_cents + print_book.best_ask_cents) // 2
                ref_spot_mid_by_root[root] = ref_mid
                # Journal the measurement inputs on EVERY cycle (pass or fail —
                # observability is part of pre-registration discipline, panel of
                # #1806): the realized |book−print| offset distribution is the
                # calibration data for any future window-tightening amendment,
                # and BRR is a ~1h TWAP ending at the print, so residual
                # deviations are the measurement working, not dislocations.
                # Carried in the cycle REPORT (which reaches journald) — the
                # oneshot's log level suppresses INFO, so a log line alone
                # never landed in the record.
                brr_tracking_by_root[root] = {
                    "measurable": True,
                    "dev_bps": _tracking_dev_bps(ref_mid, brr.value_cents),
                    "book_offset_s": (print_book.timestamp - brr.as_of).total_seconds(),
                }

        for rq in rqs:
            basis_quotes.append(
                BasisQuote(
                    root=root,
                    expiry=datetime.strptime(rq.expiry_yyyymmdd, "%Y%m%d").date(),
                    futures_bid_cents=_round_half_away(rq.bid * 100),
                    futures_ask_cents=_round_half_away(rq.ask * 100),
                    quote_ts=rq.quote_ts,
                    spot_bid_cents=spot_bid,
                    spot_ask_cents=spot_ask,
                    open_interest=None if rq.open_interest is None else int(rq.open_interest),
                    prior_settlement_cents=(
                        None if math.isnan(rq.close) else _round_half_away(rq.close * 100)
                    ),
                )
            )

    if not basis_quotes:
        raise _SkipCycle("no_fresh_spot_book")

    return (
        basis_quotes,
        brr_by_root,
        ref_spot_mid_by_root,
        sigma_daily_by_root,
        brr_tracking_by_root,
    )


# ---------------------------------------------------------------------------
# Execute
# ---------------------------------------------------------------------------


def _execute_order(
    order: BasisOrder,
    ledger: BasisLedger,
    config: BasisHarvestConfig,
    quote_by_key: dict[tuple[str, date], BasisQuote],
    *,
    now: datetime,
    as_of: date,
    brr_by_root: dict[str, int | None],
) -> bool:
    """Fill one OPEN/CLOSE/ROLL order into the ledger. Returns True if a fill applied.

    HOLD/SKIP are no-ops (return False). A CLOSE/ROLL whose settlement quote is
    absent (e.g. a dd-flatten on a contract IBKR no longer lists) is logged and
    skipped rather than crashing the cycle.
    """
    root = order.root
    spec = config.contracts[root]
    near = quote_by_key.get((root, order.expiry))
    if near is None:
        logger.warning(
            "basis_harvest: no settlement quote for %s %s@%s — cannot execute this cycle",
            order.action.value,
            root,
            order.expiry,
        )
        return False

    if order.action is BasisAction.OPEN:
        fill = fill_pair(order, near, spec, config)
        brr_cents = brr_by_root.get(root)
        if brr_cents is None:
            raise RuntimeError("invariant: BRR gather guaranteed non-None for opened root")
        dte = (order.expiry - as_of).days
        entry_gross = annualized_basis_bps(
            futures_price_cents=fill.futures_price_cents,
            spot_price_cents=brr_cents,
            days_to_expiry=dte,
        )
        ledger.apply_fill(fill, now, entry_gross_basis_bps=entry_gross)
        return True

    if order.action is BasisAction.CLOSE:
        fill = fill_pair(order, near, spec, config)
        pos = ledger.positions[root]
        holding_days = max(1, (now.date() - date.fromisoformat(pos.opened_at_iso[:10])).days)
        # apply_fill(CLOSE) sweeps the terminal VM into the per-root accumulator and
        # pops the position; close_round_trip then READS the (roll-inclusive)
        # accumulator for the capture-ratio record (B4 — no re-derivation formula).
        removed = ledger.apply_fill(fill, now)
        if removed is not None:
            ledger.close_round_trip(removed, holding_days=holding_days, now=now)
        return True

    if order.action is BasisAction.ROLL:
        far = quote_by_key.get((root, order.roll_to_expiry)) if order.roll_to_expiry else None
        if far is None:
            logger.warning(
                "basis_harvest: ROLL %s missing far quote %s — skipping",
                root,
                order.roll_to_expiry,
            )
            return False
        fill = fill_pair(order, near, spec, config, far_quote=far)
        ledger.apply_fill(fill, now)
        return True

    return False


# ---------------------------------------------------------------------------
# Measurement + tripwires
# ---------------------------------------------------------------------------


def _should_mark_today(ledger: BasisLedger, now: datetime) -> bool:
    """First successful cycle after 00:00 UTC — track via last NAV point's date."""
    if not ledger.pnl_history:
        return True
    last_ts = datetime.fromisoformat(ledger.pnl_history[-1]["ts"])
    if last_ts.tzinfo is None:
        last_ts = last_ts.replace(tzinfo=UTC)
    return last_ts.astimezone(UTC).date() != now.date()


def _persist_psr_point(
    ledger: BasisLedger,
    *,
    tbill_bps: float,
    db: Any,
) -> bool:
    """Write ONE daily PSR series point (vs daily T-bill) — observe-only, fail-soft.

    Returns True iff a row was persisted. The PSR is over the sleeve's daily NAV
    returns net of the daily T-bill benchmark (``tbill_bps/10_000/365`` per day,
    subtracted), ``n_trials=1`` (single sim book). Wrapped so a measurement error
    never breaks the trading cycle.
    """
    try:
        rets = ledger.daily_returns()
        if len(rets) < _PSR_MIN_OBS:
            return False  # below the honesty floor — do not even touch the DB
        daily_bench = tbill_bps / 10_000.0 / 365.0
        excess = [r - daily_bench for r in rets]
        psr = probabilistic_sharpe_ratio(excess, n_trials=1)
        last_ts = datetime.fromisoformat(ledger.pnl_history[-1]["ts"])
        window_anchor = (last_ts if last_ts.tzinfo else last_ts.replace(tzinfo=UTC)).astimezone(UTC)
        if db is None:
            from sibyl.db import get_db  # noqa: PLC0415 — lazy; avoids a DB import in tests

            db = get_db()
        record = persist_strategy_series_point(
            db,
            model_id=_MODEL_ID,
            model_version=_MODEL_VERSION,
            domain=_DOMAIN,
            metric_kind="psr",
            n_observations=len(rets),
            min_observations=_PSR_MIN_OBS,
            window_anchor=window_anchor,
            window_days=len(rets),
            sim=True,
            psr=psr,
            dsr=None,
            data_root=ScoreboardConfig().data_root,
        )
        return record is not None
    except Exception:  # noqa: BLE001 — observe-only; never break the cycle
        logger.warning("basis_harvest: PSR series point failed (non-fatal)", exc_info=True)
        return False


def _starvation_tripwire(
    ledger: BasisLedger,
    now: datetime,
    notifier: WebhookNotifier,
) -> None:
    """Warning webhook when no cycle has succeeded in >24h.

    Dedup is delegated to the notifier's own 300s TTL + the hourly timer cadence
    (the alert re-fires each hourly cycle while starved — acceptable and honest).
    A ledger that has never succeeded (``last_success`` is ``None``) is not
    alerted: there is no reference time to age against.
    """
    last = ledger.get_last_success()
    if last is None:
        return
    last_dt = datetime.fromisoformat(last)
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=UTC)
    age = now - last_dt
    if age > timedelta(hours=24):
        notifier.notify_sync(
            event_type="system",
            message=f"basis_harvest starvation: no successful cycle in {age} (since {last})",
            severity="warning",
        )


# ---------------------------------------------------------------------------
# Public cycle runner
# ---------------------------------------------------------------------------


async def run_once(
    *,
    config: BasisHarvestConfig | None = None,
    db: Any = None,
    ib: Any = None,
    http_get: Callable[[str], Awaitable[str]] | None = None,
    dtb3_bps: float | None = None,
    capture_dir: Path | None = None,
    state_db: PaperTradingStateDB | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    notifier: WebhookNotifier | None = None,
    settle_seconds: float = 8.0,
) -> dict[str, Any]:
    """Run one basis-harvest cycle. Returns a report dict for the CLI + tests.

    Parameters mirror the funding-orchestrator contract, plus:

    * ``dtb3_bps`` — injectable T-bill rate (bps); bypasses the FRED fetch.
    * ``capture_dir`` — Kraken LOB capture root (default: lob_store default).
    * ``state_db`` — the ledger's ``PaperTradingStateDB`` (default constructed).
    * ``db`` — the scoreboard DB for the PSR series (default ``get_db()``).
    * ``notifier`` — the webhook sink (default ``WebhookNotifier.from_env()``).
    * ``settle_seconds`` — IBKR delayed-feed settle window (0 in tests).

    Report: ``{quotes_fetched, orders_planned, fills_applied, actions,
    skipped_reason, halted, mtm_point_written, series_point_written,
    orphaned_roots, error_skip_streak, deadman_tripped}``.

    A cycle is successful when inputs are gathered and the plan is executed; the
    daily mark is optional — a mark-refused cycle still advances ``last_success``.

    Skip-streak dead-man (the 2026-08-06→10 silent-outage guard): an
    ERROR-class skip (``skipped_reason`` set and not in the frozen
    ``_EXPECTED_SKIP_REASONS`` allowlist) increments a consecutive counter
    persisted in the sleeve state; any HEALTHY cycle (``skipped_reason is
    None`` — the planner evaluated both legs and decided actions, economic
    HOLD/SKIP included) resets it; an EXPECTED skip (market-closure class —
    CME weekend/daily pause) holds the counter unchanged, so weekends never
    false-trip. When the streak reaches
    ``config.deadman_error_skip_threshold`` the report flags
    ``deadman_tripped`` and the greppable ``BASIS_HARVEST_DEADMAN`` one-liner is
    logged; the CLI then exits 2 (house convention: 2 = detected, 1 = broken)
    so the failed oneshot becomes the alert channel.
    """
    now = now if now is not None else datetime.now(UTC)
    cfg = config if config is not None else load_basis_config()
    cap = capture_dir if capture_dir is not None else DEFAULT_CAPTURE_DIR
    notif = notifier if notifier is not None else WebhookNotifier.from_env()

    report: dict[str, Any] = {
        "quotes_fetched": 0,
        "orders_planned": 0,
        "fills_applied": 0,
        "actions": [],
        "skipped_reason": None,
        "halted": False,
        "mtm_point_written": False,
        "series_point_written": False,
        "orphaned_roots": [],
        "error_skip_streak": 0,
        "deadman_tripped": False,
        # Amendment #1805 calibration record — populated after the snapshot
        # builds; {} on cycles that skip on a missing hard input BEFORE the
        # tracking measurement exists (the key is always present so report
        # shape stays uniform). Note a tracking-GATE trip is a planner skip,
        # not a cycle skip — the tripping dev_bps IS recorded.
        "brr_tracking": {},
    }

    # 0. Halt gate — before ANY I/O (no quote fetch, no ledger read).
    if is_halted(_STRATEGY):
        logger.warning("basis_harvest halted by kill-switch; skipping cycle")
        report["halted"] = True
        return report

    sdb = state_db if state_db is not None else PaperTradingStateDB(_STRATEGY, _DOMAIN)
    ledger = BasisLedger.load(cfg, sdb)

    try:
        # 1a. Futures quotes (IBKR). Any raise ⇒ skipped cycle (fail-closed).
        try:
            raw_quotes = await fetch_quotes(
                sorted(cfg.contracts), ib=ib, settle_seconds=settle_seconds
            )
        except Exception as exc:  # noqa: BLE001 — fail-closed on any adapter error
            raise _SkipCycle(f"quote_fetch_error: {exc}") from exc
        report["quotes_fetched"] = len(raw_quotes)
        if not raw_quotes:
            raise _SkipCycle("no_futures_quotes")

        # 1b. DTB3 (global hard input).
        tbill_bps = await _resolve_tbill_bps(cfg, dtb3_bps=dtb3_bps, now=now)

        # 1c. Per-root spot book + sigma + BRR + contemporaneous reference mid
        #     (amendment #1805) → planner-ready quotes.
        (
            basis_quotes,
            brr_by_root,
            ref_spot_mid_by_root,
            sigma_daily_by_root,
            brr_tracking,
        ) = await _build_market_snapshot(
            raw_quotes, cfg, capture_dir=cap, http_get=http_get, now=now
        )
        # Amendment #1805 calibration record: per-root measured deviation and
        # the realized |book−print| offset, in the journald-visible report (the
        # oneshot's log level suppresses INFO, so a log line alone never
        # reached the record).
        report["brr_tracking"] = brr_tracking

        # 2. Plan (pure). observed_dd = CURRENT drawdown from peak (recoverable
        #    7/10 tiers), NOT the monotone max_dd — reads the ledger's live NAV series.
        observed_dd_pct = ledger.current_drawdown_pct()
        as_of = now.date()
        quote_by_key = {(q.root, q.expiry): q for q in basis_quotes}
        stressed_hr_cents = _estimate_stressed_headroom_cents(
            ledger, quote_by_key, sigma_daily_by_root, cfg, now
        )
        orders = plan_basis_orders(
            basis_quotes,
            ledger.positions,
            cfg,
            tbill_bps=tbill_bps,
            brr_by_root=brr_by_root,
            ref_spot_mid_by_root=ref_spot_mid_by_root,
            sigma_daily_by_root=sigma_daily_by_root,
            sleeve_cash_cents=ledger.margin.cash_cents,
            observed_dd_pct=observed_dd_pct,
            stressed_headroom_cents=stressed_hr_cents,
            as_of=as_of,
        )
        report["orders_planned"] = len(orders)
        report["actions"] = [
            {
                "root": o.root,
                "action": o.action.value,
                "contracts": o.contracts,
                "reason": o.reason,
            }
            for o in orders
        ]

        # dry-run: plan only — no fills, no persistence, no tripwires.
        if dry_run:
            return report

        # 3. Execute OPEN/CLOSE/ROLL (quote_by_key built above for margin sizing).
        for order in orders:
            if order.action in (BasisAction.HOLD, BasisAction.SKIP):
                continue
            if _execute_order(
                order,
                ledger,
                cfg,
                quote_by_key,
                now=now,
                as_of=as_of,
                brr_by_root=brr_by_root,
            ):
                report["fills_applied"] += 1

        # 4. DD flatten/halt — the planner already emitted CLOSEs on the same
        #    observed_dd; now latch the halt file + page a critical webhook.
        if observed_dd_pct >= cfg.dd_flatten_pct:
            halt_file(_STRATEGY, f"dd_flatten {observed_dd_pct:.1f}pct")
            notif.notify_sync(
                event_type="drawdown",
                message=(
                    f"basis_harvest DD-flatten halt: observed drawdown "
                    f"{observed_dd_pct:.1f}% ≥ {cfg.dd_flatten_pct:.1f}%"
                ),
                severity="critical",
            )
            report["halted"] = True

        # 5. Measure — once per UTC day (first successful cycle).
        if _should_mark_today(ledger, now):
            try:
                mtm = ledger.mark_to_market(basis_quotes, tbill_bps=tbill_bps, now=now)
            except Exception:  # noqa: BLE001 — mark-refused; fills already committed above
                logger.warning("basis_harvest: mark_to_market raised (non-fatal)", exc_info=True)
                mtm = None
            if mtm is not None:
                report["mtm_point_written"] = True
                report["series_point_written"] = _persist_psr_point(
                    ledger, tbill_bps=tbill_bps, db=db
                )

        # 6. Expired-position orphan guard: a held position past its last-trade date
        #    that the planner could not roll/close (e.g. IBKR delisted the contract so
        #    there is no settlement quote) is a stuck leg — NAV freezes and starvation
        #    would never fire because the cycle otherwise "succeeds". Page critically
        #    and refuse to advance last_success so the starvation tripwire escalates.
        orphaned = sorted(root for root, pos in ledger.positions.items() if pos.expiry < as_of)
        if orphaned:
            report["orphaned_roots"] = orphaned
            notif.notify_sync(
                event_type="system",
                message=(
                    f"basis_harvest orphaned expired position(s) {orphaned}: past last-trade "
                    f"date as of {as_of.isoformat()} with no roll/close quote — cycle not "
                    "counted successful (NAV frozen; operator must intervene)"
                ),
                severity="critical",
            )
        else:
            # A cycle that gathered + planned (+ marked) without a hard skip or an
            # orphaned expired leg is a success.
            ledger.set_last_success(now)

    except _SkipCycle as skip:
        report["skipped_reason"] = skip.reason
        logger.info("basis_harvest cycle skipped: %s", skip.reason)
    except Exception as exc:  # noqa: BLE001 — record + fail-closed, never crash the runner
        report["skipped_reason"] = f"error: {exc}"
        logger.warning("basis_harvest cycle errored: %s", exc, exc_info=True)

    # Finalize — runs on BOTH success and skip (NOT on halt/dry-run early returns):
    # the starvation tripwire fires regardless, and the ledger is always persisted
    # (last_success only advanced on a successful cycle above).
    if not dry_run:
        # Skip-streak dead-man: ERROR-class skips accrue in the durable sleeve
        # state; a HEALTHY cycle resets; an EXPECTED skip (market closure —
        # _EXPECTED_SKIP_REASONS) HOLDS the streak unchanged. At the threshold
        # the one-liner below is the greppable journal marker and the CLI exits
        # 2. Keeps firing on every error cycle past the threshold (like
        # starvation).
        skipped = report["skipped_reason"]
        if skipped is None:
            ledger.error_skip_streak = 0
        elif _is_error_skip(skipped):
            ledger.error_skip_streak += 1
            if ledger.error_skip_streak >= cfg.deadman_error_skip_threshold:
                report["deadman_tripped"] = True
                logger.error(
                    "BASIS_HARVEST_DEADMAN streak=%d reason=%s",
                    ledger.error_skip_streak,
                    skipped,
                )
        report["error_skip_streak"] = ledger.error_skip_streak
        _starvation_tripwire(ledger, now, notif)
        # save persists applied fills even on later failures;
        # last_success only advances on gathered+planned success.
        ledger.save()

    return report


def run_once_sync(**kwargs: Any) -> dict[str, Any]:
    """Synchronous wrapper for the Typer CLI + cron entrypoints."""
    import asyncio  # noqa: PLC0415 — lazy; keeps the module import cheap

    return asyncio.run(run_once(**kwargs))
