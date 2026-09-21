"""Crypto scalar-bracket geometry + decision->settle horizon bucket.

Shared by two callers that must stamp IDENTICAL bracket geometry onto a
crypto ``alpha_event_ledger`` row:

* ``LiveTrader._record_alpha_prediction`` (the production record path).
* ``ShadowForecaster.observe`` (Phase 1, ADR-023) via the seam in
  ``directional.py``/``hybrid.py``.

A row missing ``floor_strike`` isn't dropped -- it's silently mis-scored:
the RPS scoreboard's bracket sort (``scoreboard.py::_bracket_sort_key``)
defaults a missing floor to ``-inf``, so the partition degrades to
arbitrary order instead of raising. Both callers deriving geometry from
this ONE module (instead of two independently-maintained copies) is what
keeps that guarantee honest.

Lifted verbatim out of ``live_trader.py`` (2026-07-04, Phase 1 Task 3 Step
0 -- the geometry-forwarding hard prerequisite); ``live_trader.py``
re-exports both names for backward compatibility with its existing tests
and call site.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sibyl.domains.crypto.parser import CryptoContractParser

logger = logging.getLogger(__name__)

# Module-level, reused crypto parser (stateless regex + in-memory bracket
# cache, no I/O). Both callers run this on the trade path (once per scored
# signal / shadow observation), so we construct ONE instance here rather
# than per call.
_CRYPTO_PARSER = CryptoContractParser()


def crypto_scalar_bracket_fields(
    signal: Any,
) -> tuple[str | None, str | None, float | None, float | None]:
    """Bracket geometry + event key for a crypto scalar-bracket prediction.

    Returns ``(event_ticker, strike_type, floor_strike, cap_strike)``.

    ``signal`` is duck-typed: any object exposing ``.contract_id`` (str)
    satisfies this — a real ``Signal``, or a lightweight stand-in built at a
    seam that has a contract_id but no full Signal yet.

    The values feed ``AlphaEventLedger.record_prediction`` so the settled
    ledger row carries the ORDERED-partition geometry the RPS scoreboard
    needs (``_bracket_sort_key`` orders on ``floor_strike``;
    ``scalar_bracket_event_id`` groups the legs). Best-effort: any parse
    miss yields ``None`` so the row still lands (the completeness gate
    drops geometry-less events).

    Geometry comes from the venue and nowhere else — the live scan cache, via
    ``CryptoContractParser.parse``, which itself returns ``None`` when the
    venue's ``strike_type`` for that contract is not available. This function
    used to fall back to the ticker letter (``T -> greater``, ``B -> less``)
    when the cache was cold, stamping a GUESSED direction into an append-only
    ledger whose rows are later scored against the venue's own settlement
    (#2283). That fallback is gone: an unscanned contract lands with
    ``strike_type=None`` and is dropped by the completeness gate — a visible
    absence instead of a confident wrong ordering.
    """
    event_ticker: str | None = None
    strike_type: str | None = None
    floor_strike: float | None = None
    cap_strike: float | None = None
    try:
        from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

        cid = getattr(signal, "contract_id", "") or ""
        event_ticker = scalar_bracket_event_id(cid)
        meta = _CRYPTO_PARSER.parse(cid)
        if meta is not None:
            extra = meta.extra or {}
            st = extra.get("strike_type")
            if st is not None:
                strike_type = str(st)
                fl = extra.get("floor")
                cp = extra.get("cap")
                floor_strike = float(fl) if fl is not None else None
                cap_strike = float(cp) if cp is not None else None
    except Exception:  # noqa: BLE001 — never block the trade path
        logger.debug("crypto scalar-bracket geometry parse failed", exc_info=True)
    return event_ticker, strike_type, floor_strike, cap_strike


def crypto_horizon_bucket(signal: Any) -> str:
    """Decision->settle horizon bucket for a crypto prediction (NOT a constant).

    ``signal`` is duck-typed: any object exposing ``.contract_id`` (str) and
    ``.created_at`` (datetime) satisfies this.

    Computes hours from the decision time (``signal.created_at``) to the
    contract expiry (parsed from the ticker) and buckets it. Crypto Kalshi
    events span intraday -> multi-day, so a single constant bucket would be
    a lie; this returns a real per-prediction bucket and only falls back to
    ``"unknown"`` when the expiry truly cannot be parsed.

    Reads ``parse_expiry_fields``, not ``parse``: the expiry instant IS in the
    ticker string, so it stays available for an unscanned contract that ``parse``
    now refuses over its unverifiable direction (#2283). Nothing here reads a
    direction, and the dict it gets back does not carry one.
    """
    try:
        extra = _CRYPTO_PARSER.parse_expiry_fields(getattr(signal, "contract_id", "") or "")
        if extra is None:
            return "unknown"
        y = extra.get("expiry_year")
        mo = extra.get("expiry_month")
        d = extra.get("expiry_day")
        if not (y and mo and d):
            return "unknown"
        hh = int(extra.get("expiry_hour_utc", 23))
        mm = int(extra.get("expiry_minute_utc", 59))
        expiry = datetime(int(y), int(mo), int(d), hh, mm, tzinfo=UTC)
        decided = getattr(signal, "created_at", None) or datetime.now(UTC)
        hours = (expiry - decided).total_seconds() / 3600.0
        if hours <= 1:
            return "<=1h"
        if hours <= 4:
            return "1-4h"
        if hours <= 24:
            return "4-24h"
        if hours <= 168:
            return "1-7d"
        return ">7d"
    except Exception:  # noqa: BLE001
        logger.debug("crypto horizon bucket compute failed", exc_info=True)
        return "unknown"


# How stale a scan-cache quote may be before it stops counting as an observation
# of the market. This bound exists for ONE job: catching a DEAD SCANNER. A stalled
# or crashed refresher leaves a fully-populated cache behind, and without an age
# check those frozen quotes would be recorded as current market prices forever —
# rows present, so a row-count check reports health.
#
# It is deliberately NOT a freshness policy for the METRIC. Every recovered quote
# is PERSISTED with its `quote_observed_at` (migration 061), so a scorer can apply
# whatever freshness rule it wants after the fact; refusing to RECORD is strictly
# worse, because the alternative is not a fresher quote, it is no observation at
# all.
#
# That sentence was FALSE when first written, and the falsehood is the whole reason
# migration 061 exists: `record_prediction` builds its INSERT from a fixed
# `_INSERT_COLUMNS` tuple and `Signal.metadata` is never persisted, so the
# `quote_observed_at` this path stamped went nowhere and no downstream filter was
# possible. A bound is only as honest as the thing it defers to.
#
# SIZED TO THE WRITER'S CADENCE, which is NOT the poll cycle. `_SCANNED_AT` is
# written only by `bracket_scan.register_scanned_markets`, reached from
# `LiveTrader._contract_refresh_loop` -> `_contract_refresher` ->
# `scan_and_register_sync`. That loop sleeps `contract_refresh_interval_seconds`,
# which is 3600 in BOTH `live_crypto.toml:63` and `paper_crypto.toml:123` — while
# `_record_crypto_full_ladders` runs every POLL cycle (60s live / 30s paper).
#
# An earlier revision of this constant said "the refresher re-scans each cycle"
# and set 120s from the POLL interval. That was wrong, and measurably so: at 120s
# the cache is fresh for 120 of every 3600 seconds, so ~96.7% of ladder writes
# would have re-booked the unknown-marker and the recovery would have been inert
# for all but 3% of rows. Two refresh intervals is the honest bound — it still
# catches a refresher that has missed two consecutive scans, which is the failure
# this guards.
CONTRACT_REFRESH_INTERVAL_S = 3600.0
SCAN_QUOTE_MAX_AGE_S = 2 * CONTRACT_REFRESH_INTERVAL_S


def scanned_quote_cents(ticker: str) -> tuple[int, int, datetime] | None:
    """Real two-sided touch for ``ticker`` from the scan cache, age-checked.

    Returns ``(bid_cents, ask_cents, observed_at)`` or ``None`` when there is no
    usable quote. ``None`` means "we do not know what the market said", and
    callers MUST keep the unknown-marker rather than substituting a number —
    recording a fabricated price is what made 90% of the ledger's price column
    meaningless.

    Returns BOTH SIDES, not a mid, because ``market_price_cents`` is the
    TRADED-SIDE price (#1606): a YES entry pays the ask, a NO entry costs
    ``100 - bid``. Writing a mid here would introduce a third convention into a
    column that already has exactly one, and
    ``scoreboard.canonical_market_p_yes_cents`` — which complements NO rows to
    recover the bid — would silently mix mids with touch prices. Its docstring
    says so directly: "Do not 'fix' this by canonicalizing at the write site."

    A quote is usable only if the book is genuinely two-sided:
    ``two_sided_quote_ok`` rejects one-sided, crossed and out-of-range books, so
    a missing side can never be laundered into a price. That guard matters
    because an invented quote becomes an invented edge downstream.
    """
    from sibyl.domains.crypto.bracket_scan import get_scanned_market, scanned_at
    from sibyl.markets.paper_client import two_sided_quote_ok

    observed_at = scanned_at()
    if observed_at is None:
        return None
    age_s = (datetime.now(UTC) - observed_at).total_seconds()
    # Negative age = clock skew; treat as unusable rather than trusting it.
    if not 0 <= age_s <= SCAN_QUOTE_MAX_AGE_S:
        return None
    scanned = get_scanned_market(ticker)
    if scanned is None:
        return None
    bid, ask = scanned.get("yes_bid"), scanned.get("yes_ask")
    # `two_sided_quote_ok` already rejects anything non-integral, but it is not a
    # TypeGuard, so the isinstance pair is what lets the arithmetic below be typed
    # rather than cast. Keep both: the helper owns the RANGE rule (1 <= bid <= ask
    # <= 99, no one-sided or crossed book) and is the thing to change if that rule
    # moves; these two lines only narrow the type.
    if not isinstance(bid, int) or not isinstance(ask, int):
        return None
    if not two_sided_quote_ok(bid, ask):
        return None
    return bid, ask, observed_at


def traded_side_quote(model_prob_cents: int, bid: int, ask: int) -> tuple[Any, int, int]:
    """``(side, traded_side_price_cents, edge_cents)`` for a two-sided touch.

    The side is chosen against the MID — the mid is the fair reference for WHICH
    side is worth taking — but the recorded price is the cost of the side actually
    taken, because `market_price_cents` is the traded-side price and the executed
    block reuses that column as the fill cost basis (#1606). Mirrors
    ``directional.py``: a YES entry pays the ask, a NO entry costs ``100 - bid``.

    The edge is likewise on the side taken, so it is comparable across sides:

        YES:  P(YES) - cost(YES)  =  model - ask
        NO :  P(NO)  - cost(NO)   =  (100 - model) - (100 - bid)  =  bid - model

    Both can be negative — a bracket the model likes less than the market does is
    a real observation, and clamping it to zero would erase exactly the rows an
    edge-vs-market metric needs.

    WHAT THE SIDE MEANS FOR A NON-TRADING IDENTITY. The ShadowForecaster never
    trades, so "which side would I take" is an execution assumption with no
    referent for it. It is recorded anyway, deliberately, because `edge_cents` and
    `market_price_cents` are EXPECTANCY quantities — what taking this view would
    have cost — and expectancy is only defined against a side. The panel's
    objection is nonetheless correct about the OTHER consumer: a market baseline
    derived from `market_price_cents` alone inherits this side choice and so
    becomes a function of the model being benchmarked, which is invalid for
    `rps_skill`.

    That is why migration 061 stores `quote_bid_cents`/`quote_ask_cents` — the RAW
    touch, unchanged by the side. The two roles are now separable at scoring time:
    expectancy reads the traded side, forecast skill reads the raw touch. This
    function stays side-native on purpose; the fix belongs in the scorer, not here,
    and canonicalizing at the write site would corrupt the fill cost basis (see
    `scoreboard.canonical_market_p_yes_cents`, which says so explicitly).
    """
    # Deferred: `markets.base` pulls the exchange client layer, and this module is
    # imported on the record path of BOTH identities. Keep it lazy so importing the
    # geometry helpers never drags a venue SDK in behind them.
    from sibyl.markets.base import Side

    # 2*model >= bid+ask is `model >= mid` without introducing a fractional mid.
    if 2 * model_prob_cents >= bid + ask:
        return Side.YES, ask, model_prob_cents - ask
    return Side.NO, 100 - bid, bid - model_prob_cents
