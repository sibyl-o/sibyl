"""Equities paper-decision slate ledger — the ADR-027 measurement precondition.

ADR-027's mandate is **edge vs market**. The canonical production strategy is
Equities v7 (LightGBM LambdaRank cross-sectional ranker). Measured on
production today:

    domain      ledger_rows   series_rows
    crypto      1,142,159     792
    equities    0             40

Crypto, nfl, mlb, nhl, weather and economics all write to
``alpha_event_ledger`` — the ADR-021 provenance keystone that ties a
settlement back to the ``(model_id, model_version)`` that produced the
prediction. **Equities writes nothing.** Its 40 series rows come from
``scoreboard.persist_equities_rank_ic_point`` (via ``festina_cli``), which
persists one already-aggregated IC per rebalance: there are no per-name rows
underneath, so the aggregate cannot be decomposed, audited, re-scored at a
different horizon, or compared against what the market said. The strategy the
whole campaign is about is therefore structurally unmeasurable on the mandated
metric.

This module records the **daily ranked slate**: one open ledger row per name,
minted at decision time, carrying the rank and the decision-time price. Forward
returns are back-filled later from the price store (the Phase-2 settler; see
"Not in scope" below), exactly as every other domain's settlement back-fills
its open rows.

Four decisions this module makes, all load-bearing
--------------------------------------------------

**1. What the natural key means for a slate.**
``alpha_event_ledger_natural_key`` is ``UNIQUE (model_id, model_version,
contract_id, predicted_at)``. There is no "contract" in a cross-sectional
equity slate, so:

* ``contract_id`` = the NAME, namespaced: ``EQ:<TICKER>``. Namespaced because
  ``lookup_open_identity`` matches on ``contract_id`` alone across all domains,
  and a bare ``AAPL`` would sit in the same key space as a venue ticker.
* ``event_ticker`` = the SLATE, ``EQSLATE:<session-date>[:<slate_id>]``. This is
  the true analogue of crypto's bracket partition / weather's ladder: the set of
  rows that form ONE cross-section, which is the unit a rank IC is computed over
  and the join key for a same-slate paired comparison against a challenger
  (which carries a different model identity but the SAME event_ticker).
* ``predicted_at`` = the **session date**, not the wall clock (see
  :func:`slate_decision_time`). A rebalance is a daily decision; if two runs of
  the same day's slate stamped two wall-clock times they would be two distinct
  natural keys and the same decision would be counted twice — the equities
  analogue of the 11x economics double-count. Anchoring on the date makes a
  re-run collide on the key and become a PG-level no-op.

  The cost is explicit: the intraday decision time is NOT preserved (there is no
  column for it). The true ``as_of`` is still used for the price gates below, so
  nothing about market-relativity is weakened by the anchoring.

**2. A ranker is not a binary forecaster.**
v7 emits an ORDERING over names, not a probability per name. So:

* ``predicted_rank`` (nullable INTEGER, already in the schema) carries the real
  content: the 1-based rank within the slate.
* ``predicted_prob`` is ``NOT NULL``, and there is no honest probability to put
  in it. This module writes :data:`RANK_ONLY_PREDICTED_PROB` = ``NaN``. NaN is
  not a value dressed up as a forecast: a Brier/log-loss/calibration computed
  over it comes out NaN — visible — whereas a fabricated 0.5 would produce a
  perfectly plausible 0.25 that nobody would ever question. A normalized rank
  in [0,1] would be worse still: it is arithmetically well-behaved AND wrong.
* ``edge_cents`` (``model_prob_cents - market_price_cents``) is undefined
  without a probability, so it is NULL — never 0, which reads as "no edge".
* ``side``/``side_known``: an equity rank has no YES/NO side. ``side`` is NULL
  and ``side_known`` is FALSE, which is exactly what that column is for.

**3. Market-relative from the start.**
The natural analogue of a Kalshi quote is the decision-time price, in INTEGER
CENTS (project rule: no floats for money; $185.32 -> 18532). A price is recorded
only when it is demonstrably a decision-time observation. It is marked UNKNOWN —
``market_price_cents = NULL`` plus the positive
:data:`~sibyl.learning.alpha_event_ledger.MARKET_PRICE_UNKNOWN_KEY` marker so
the ledger's convenience fallback cannot launder ``price_cents`` back into the
measurement column — when:

* no price was supplied (``no_quote``);
* the price carries no observation time (``no_observation_time``) — an unstamped
  quote cannot be shown not to be lookahead;
* the observation is AFTER the decision (``lookahead``) — an unconditional
  guard needing no threshold;
* the observation is older than an opt-in ``max_price_age`` (``stale``) — the
  dead-producer failure mode ``live_trader._SCAN_QUOTE_MAX_AGE_S`` exists for.
  Off by default: an equity slate legitimately decides off the prior close,
  which is ~17h old on a normal Tuesday and ~65h after a long weekend, so
  there is no defensible universal bound; the caller sets one if its feed has
  one.

The observation TIMESTAMP itself is not persisted — ``alpha_event_ledger`` has
no column for it — so it is enforced as a gate rather than stored. Persisting it
needs a migration (out of scope here).

**4. Record-only.** Nothing here places, sizes, or influences an order. The
object handed to the ledger carries ``quantity=0`` and this module imports no
executor, router, or broker.

Not in scope
------------
* The forward-return settler that calls ``mark_settled_forecasts`` once
  ``T+horizon`` prices exist (``festina/forward_returns.py::excess_forward_return``
  is the computation; the sweep is a separate unit of work).
* Wiring. This module is a library; the call site lives in the Festina run path,
  which this change does not own.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

import structlog

from sibyl.learning.alpha_event_ledger import MARKET_PRICE_UNKNOWN_KEY, mint_signal_provenance
from sibyl.learning.prob_convention import ProbConvention, declare

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sibyl.markets.base import Side
    from sibyl.trading.signal import Signal

logger = structlog.get_logger(__name__)

#: Ledger ``domain`` for every row this module writes.
EQUITIES_SLATE_DOMAIN = "equities"

#: Default ledger ``strategy`` tag. Distinct from the festina executor's own
#: strategy names: these rows are the MODEL's decisions (including names that
#: never trade), not the executor's fills.
EQUITIES_SLATE_STRATEGY = "equities_slate"

#: ``contract_id`` namespace. A slate row's contract is a NAME, not a venue
#: contract; the prefix keeps it out of the venue-ticker key space that
#: ``AlphaEventLedger.lookup_open_identity`` searches without a domain filter.
EQUITY_CONTRACT_PREFIX = "EQ:"

#: ``event_ticker`` namespace — the cross-section (slate) key.
EQUITY_SLATE_PREFIX = "EQSLATE:"

#: What goes in the NOT-NULL ``predicted_prob`` column for a pure ranker.
#:
#: NaN, deliberately: see decision (2) in the module docstring. Do NOT "fix"
#: this to 0.5, to a normalized rank, or to a softmax of the model score — each
#: of those is a fabricated probability that scores as a real one.
RANK_ONLY_PREDICTED_PROB = float("nan")

# Forward-return alignment (and therefore the session-date anchor) is defined on
# the NYSE calendar; mirrors ``festina/forward_returns.py``.
_NY = ZoneInfo("America/New_York")


# ── Pure helpers ───────────────────────────────────────────────────────────


def equity_contract_id(ticker: str) -> str:
    """``AAPL`` -> ``EQ:AAPL`` (upper-cased, whitespace-stripped)."""
    return f"{EQUITY_CONTRACT_PREFIX}{ticker.strip().upper()}"


def ticker_from_contract_id(contract_id: str) -> str | None:
    """Inverse of :func:`equity_contract_id`; ``None`` for a non-equity id.

    The forward-return settler needs the bare ticker to hit the price store, so
    the namespacing has to be reversible — and reversibly ABSENT for any row
    that is not an equities slate row.
    """
    if not contract_id.startswith(EQUITY_CONTRACT_PREFIX):
        return None
    return contract_id[len(EQUITY_CONTRACT_PREFIX) :] or None


def slate_decision_time(as_of: datetime) -> datetime:
    """The natural-key time axis for a slate: its NY session DATE at 00:00 UTC.

    Two runs of the same day's slate must produce the SAME ``predicted_at`` or
    the natural key cannot dedup them (see decision (1) in the module
    docstring). The NY calendar date is the honest grouping — a slate computed
    at 22:00 ET belongs to that day's session, not to the next UTC day — and
    00:00 UTC is a neutral, monotone label for it (never a market timestamp, so
    it can never be misread as an execution time). A naive ``as_of`` is treated
    as UTC with a warning, mirroring the live-trader convention.
    """
    if as_of.tzinfo is None:
        logger.warning("equities slate as_of is tz-naive; assuming UTC", as_of=as_of.isoformat())
        as_of = as_of.replace(tzinfo=UTC)
    ny = as_of.astimezone(_NY)
    return datetime(ny.year, ny.month, ny.day, tzinfo=UTC)


def slate_event_ticker(decision_time: datetime, slate_id: str | None = None) -> str:
    """The cross-section key shared by every name of one slate."""
    base = f"{EQUITY_SLATE_PREFIX}{decision_time.date().isoformat()}"
    return f"{base}:{slate_id}" if slate_id else base


@dataclass(frozen=True)
class SlateName:
    """One name of a ranked slate, as the model decided it.

    ``price_cents`` is the decision-time price in INTEGER CENTS ($185.32 ->
    18532) and ``price_observed_at`` is when that price was observed — both
    optional, because "we had no quote" is a fact worth recording honestly and
    a guessed price is not (see decision (3)).
    """

    ticker: str
    rank: int  # 1 = strongest conviction
    score: float | None = None  # raw model score; diagnostic, not persisted
    price_cents: int | None = None
    price_observed_at: datetime | None = None


@dataclass(frozen=True)
class SlateWriteResult:
    """Outcome of one :meth:`EquitiesSlateLedger.record_slate` call.

    ``unknown_price_reasons`` is broken out per reason on purpose: a
    measurement instrument that silently loses market-relativity is the failure
    mode this module exists to prevent, so "how many names had no usable quote,
    and why" must be readable by the caller, not just by grep.
    """

    attempted: int = 0
    recorded: int = 0
    unknown_price: int = 0
    errors: int = 0
    event_ticker: str = ""
    decision_time: datetime | None = None
    unknown_price_reasons: Mapping[str, int] = field(default_factory=dict)


def rank_names(scores: Mapping[str, float]) -> list[SlateName]:
    """Turn ``{ticker: score}`` into a deterministically ranked slate.

    Descending by score, ties broken on ticker ascending — a non-deterministic
    tie order would make the recorded ranks (and therefore the rank IC computed
    from them) irreproducible across runs of the same slate. Non-finite scores
    are DROPPED rather than sorted to an arbitrary end: a NaN score is an
    absent opinion, and ranking it would invent one.
    """
    finite = [(t, float(s)) for t, s in scores.items() if s is not None and math.isfinite(float(s))]
    finite.sort(key=lambda kv: (-kv[1], kv[0]))
    return [SlateName(ticker=t, rank=i, score=s) for i, (t, s) in enumerate(finite, start=1)]


# ── The record object handed to the ledger ─────────────────────────────────


@dataclass
class _SlateRecord:
    """Structural stand-in for ``Signal`` on the ledger's write path.

    ``Signal`` cannot express this row honestly: ``side`` is a non-optional
    ``Side`` enum and ``edge_cents`` a non-optional ``int``, so using one would
    force a fabricated YES side (``side_known=TRUE``, a lie) and a fabricated
    0-cent edge. Both of those are precisely the "plausible placeholder" class
    of defect that has cost this repo months of unmeasurable rows, so the
    record carries ``side=None`` / ``edge_cents=None`` and is cast to ``Signal``
    at the one call boundary.

    The ledger reads only attributes; ``tests/unit/execution/
    test_equities_slate_ledger.py::test_record_object_supplies_every_attribute_
    the_ledger_reads`` pins that contract so a future ledger refactor cannot
    silently return equities to zero rows.
    """

    contract_id: str
    strategy: str
    created_at: datetime
    #: NOT-NULL column, no honest value for a ranker — see RANK_ONLY_PREDICTED_PROB.
    model_prob: float = RANK_ONLY_PREDICTED_PROB
    #: Only consulted by the ledger's fallback, which the UNKNOWN marker disarms.
    price_cents: int | None = None
    #: NULL: undefined without a probability. Never 0 ("no edge").
    edge_cents: int | None = None
    #: NULL -> the ledger writes side=NULL, side_known=FALSE.
    side: Side | None = None
    #: Record-only. This object is never converted to an order.
    quantity: int = 0
    confidence: float = 0.0
    domain: str = EQUITIES_SLATE_DOMAIN
    metadata: dict[str, Any] = field(default_factory=dict)


# ── Writer ─────────────────────────────────────────────────────────────────


class EquitiesSlateLedger:
    """Record-only writer for the equities ranked slate.

    Fail-soft by construction, matching every other ledger writer: a single
    name that fails is logged, counted, and skipped (the rest of the slate
    still lands), and no exception can reach the caller. There is deliberately
    NO process-level "already recorded" memo — the DB natural key is the
    idempotency mechanism, so a partially-written slate stays retryable.
    """

    def __init__(
        self,
        ledger: Any | None = None,
        *,
        domain: str = EQUITIES_SLATE_DOMAIN,
        strategy: str = EQUITIES_SLATE_STRATEGY,
    ) -> None:
        if ledger is None:
            from sibyl.learning.alpha_event_ledger import AlphaEventLedger

            ledger = AlphaEventLedger()
        self._ledger = ledger
        self.domain = domain
        self.strategy = strategy

    def record_slate(
        self,
        names: Iterable[SlateName],
        *,
        model_id: str,
        model_version: int | None,
        as_of: datetime,
        model_dir: Path | str | None = None,
        horizon_bucket: str | None = None,
        slate_id: str | None = None,
        challenger_name: str | None = None,
        regime_id: str | None = None,
        is_backtest: bool = False,
        max_price_age: timedelta | None = None,
    ) -> SlateWriteResult:
        """Write one open ledger row per name of the slate.

        Args:
            names: The ranked slate. ``rank`` is 1-based; :func:`rank_names`
                derives it from raw scores.
            model_id / model_version: The identity that RANKED the slate —
                supplied by the caller, never inferred here (mirrors
                ``ShadowForecaster``: identity resolved inside a record path is
                how rows get mis-attributed). ``festina_cli._resolve_equities_model``
                is the canonical resolver.
            as_of: The TRUE decision wall-clock. Used for the lookahead and
                staleness gates; the natural key uses its session date
                (:func:`slate_decision_time`).
            horizon_bucket: The slate's intended forward horizon, e.g. ``"90d"``.
                Scoring the same rows at a shorter proxy horizon is a scorer-side
                choice (``festina_cli._EQUITIES_PROXY_HORIZONS``) — it does not
                need, and must not mint, a second row per name.
            is_backtest: Tag historical/backfilled rebalances so they never
                enter the production scoreboard.
            max_price_age: Opt-in staleness bound on the decision-time quote.

        Returns:
            A :class:`SlateWriteResult`. Never raises.
        """
        names = list(names)
        attempted = len(names)
        try:
            decision_time = slate_decision_time(as_of)
            event_ticker = slate_event_ticker(decision_time, slate_id)
        except Exception:  # noqa: BLE001 — fail-soft: measurement never breaks a caller
            logger.warning("equities slate: could not derive the slate key", exc_info=True)
            return SlateWriteResult(attempted=attempted, errors=attempted)

        if not model_id or model_version is None:
            # LOUD, not a silent skip: an unattributable slate is a measurement
            # outage, and the ledger would otherwise drop each row one warning
            # at a time with no total anywhere.
            logger.warning(
                "equities slate: DROPPING the whole slate — unresolved model identity",
                model_id=model_id,
                model_version=model_version,
                event_ticker=event_ticker,
                n_names=attempted,
            )
            return SlateWriteResult(
                attempted=attempted,
                errors=attempted,
                event_ticker=event_ticker,
                decision_time=decision_time,
            )

        recorded = 0
        errors = 0
        reasons: dict[str, int] = {}

        for name in names:
            try:
                ticker = (name.ticker or "").strip().upper()
                if not ticker:
                    # An empty contract_id would be an unjoinable row, not a
                    # cheap one — refuse it rather than write a NULL-name row.
                    logger.warning(
                        "equities slate: blank ticker skipped", event_ticker=event_ticker
                    )
                    errors += 1
                    continue

                price_cents, reason = _resolve_decision_price(
                    name, as_of=as_of, max_price_age=max_price_age
                )
                if reason is not None:
                    reasons[reason] = reasons.get(reason, 0) + 1

                metadata: dict[str, Any] = {
                    # Positive UNKNOWN marker: without it the ledger falls back
                    # to ``price_cents`` and the "no quote" fact is destroyed.
                    **({MARKET_PRICE_UNKNOWN_KEY: True} if price_cents is None else {}),
                    "slate_rank": int(name.rank),
                    "rank_only": True,
                }
                # prob_convention (migration 071): predicted_prob is the rank-only NaN
                # sentinel, a probability of nothing. Declared, so no scorer can read it
                # as a binary forecast.
                declare(
                    metadata,
                    ProbConvention.NOT_PROBABILITY,
                    "writer:equities_slate/rank_only_nan",
                )
                if name.score is not None and math.isfinite(float(name.score)):
                    metadata["model_score"] = float(name.score)

                record = _SlateRecord(
                    contract_id=equity_contract_id(ticker),
                    strategy=self.strategy,
                    created_at=decision_time,
                    price_cents=price_cents,
                    domain=self.domain,
                    metadata=metadata,
                )
                signal = cast("Signal", record)
                mint_signal_provenance(
                    signal,
                    model_id=model_id,
                    model_version=int(model_version),
                    model_dir=model_dir,
                    regime_id=regime_id,
                    challenger_name=challenger_name,
                )
                prediction_id = self._ledger.record_prediction(
                    signal,
                    # The ledger column is the MEASUREMENT: NULL means "no
                    # decision-time quote", and must never receive a
                    # placeholder standing in for one.
                    market_price_cents=price_cents,
                    predicted_rank=int(name.rank),
                    event_ticker=event_ticker,
                    horizon_bucket=horizon_bucket,
                    is_backtest=is_backtest,
                    record_only=True,
                )
                if prediction_id is not None:
                    recorded += 1
            except Exception:  # noqa: BLE001 — fail-soft per name; the rest of the slate still lands
                logger.warning(
                    "equities slate: name failed to record",
                    ticker=getattr(name, "ticker", "?"),
                    event_ticker=event_ticker,
                    exc_info=True,
                )
                errors += 1

        unknown = sum(reasons.values())
        if unknown:
            logger.info(
                "equities slate: names recorded without a decision-time quote",
                event_ticker=event_ticker,
                unknown_price=unknown,
                reasons=reasons,
            )
        return SlateWriteResult(
            attempted=attempted,
            recorded=recorded,
            unknown_price=unknown,
            errors=errors,
            event_ticker=event_ticker,
            decision_time=decision_time,
            unknown_price_reasons=reasons,
        )


def _resolve_decision_price(
    name: SlateName, *, as_of: datetime, max_price_age: timedelta | None
) -> tuple[int | None, str | None]:
    """The recordable decision-time price, or ``(None, reason)``.

    Returns integer cents when the supplied quote is demonstrably a
    decision-time observation, else ``None`` plus the reason it is unknown. The
    gates run against the TRUE ``as_of``, never the session-date natural key —
    a 10:30 ET quote is not lookahead just because the key is anchored to 00:00
    UTC of the same session.
    """
    if name.price_cents is None:
        return None, "no_quote"
    observed = name.price_observed_at
    if observed is None:
        # An unstamped quote cannot be shown to predate the decision. Recording
        # it would make a possible lookahead indistinguishable from a real
        # observation, so it is UNKNOWN rather than assumed-good.
        return None, "no_observation_time"
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=UTC)
    decision = as_of if as_of.tzinfo is not None else as_of.replace(tzinfo=UTC)
    if observed > decision:
        return None, "lookahead"
    if max_price_age is not None and (decision - observed) > max_price_age:
        # Dead-producer guard: a stalled feed leaves a fully-populated cache
        # behind, so an age-blind reader keeps recording frozen quotes as
        # current market prices forever.
        return None, "stale"
    return int(name.price_cents), None
