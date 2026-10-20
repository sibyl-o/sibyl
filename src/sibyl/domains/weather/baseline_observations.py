"""The unselected observation set — weather's missing market baseline.

Weather writes a ledger row for every contract that cleared ``min_edge_cents``.
That is a selection on DISAGREEMENT WITH THE MARKET, so any statistic computed
about the market on those rows returns the selection rule rather than the market.
Measured 2026-08-29 across 4,575 settled rows: contracts the market quoted at 3c
resolved YES 63.6% of the time and contracts quoted at 96c resolved YES 0.0% — an
exactly inverted calibration curve, and a t=15.57 "skill" against it. Both were
artifacts. Neither survived contact with the question "what set is this?".
(4,575 is that day's CALIBRATION census — every settled weather row. The 4,516
cited beside ``measurement_health.STALE_OPEN_THRESHOLD_HOURS["weather"]`` is the
same snapshot's TIME-TO-RESOLUTION census, the rows that statistic could be
computed over: two populations of one day, not a disagreement, and neither is a
live count.)

Being a pre-gate record domain (ADR-021 #52-weather) removed the *risk-approval*
selection layer, and was panel-endorsed for exactly that reason. It could not
remove this one: :meth:`_record_alpha_prediction` takes a ``Signal``, and the
strategies return before constructing one ::

    if total_edge < self._config.min_edge_cents:
        return []          # no Signal exists, so nothing is recorded

These observations are the complement — one uniform row per SCANNED contract,
carrying the model's coherent ladder probability and the real two-sided quote,
whether or not any strategy had an opinion worth trading.

**The two row kinds are self-sufficient; never union them.** ``record_only=True``
rows are the complete unselected OBSERVATION set (uniform P(YES), real quote,
quantity 0). ``record_only=False`` rows are the DECISION set (side-relative
confidence, traded size). Analysing a union re-introduces the selection through
the back door, and — the subtler trap — so does treating the observations as
"the rows we did NOT trade": that set over-represents model/market agreement,
because disagreement is exactly what got traded out of it. Filter to one kind.

Deliberately a pure function over injected lookups. The caller owns where
probabilities and quotes come from; this owns what a valid observation IS, so the
rules can be tested without a trader, a model, or a market.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any, NamedTuple

from sibyl.learning.prob_convention import ProbConvention, declare
from sibyl.markets.base import Side
from sibyl.trading.signal import Signal

__all__ = ["ObservedQuote", "build_observation_signals", "is_recordable_touch"]

#: A quote older than this describes a market that is no longer there. A SECOND
#: bound, applied on top of the producer's ``fresh`` verdict (see
#: :class:`ObservedQuote`) — the paper book calls a quote fresh for
#: ``QUOTE_MAX_AGE_S`` (900s), which is right for "may the strategy still price
#: against it" and too loose for "was the market there at this ``predicted_at``".
_MAX_QUOTE_AGE_S = 300.0


class ObservedQuote(NamedTuple):
    """The installed two-sided quote as the producer reports it — facts, uncoerced.

    ``fresh`` is the producer's own verdict on whether ``bid``/``ask`` are still
    the touch the book serves (for the paper client, ``quote_quality()["fresh"]``
    — the SAME authority ``LiveTrader._stamp_quote_metadata`` gates the decision
    rows on, so the two cohorts agree on what a touch is). ``age_s`` is the
    quote's age at observation time; ``source`` names what installed it
    (``kalshi_live`` / ``model_seed`` / ...). ``bid``/``ask`` are typed ``Any``
    on purpose: the builder validates before it converts.
    """

    bid: Any
    ask: Any
    observed_at: datetime
    age_s: Any
    source: str
    fresh: bool


# What a scanned contract can fail to become, and why. Reported rather than
# dropped: a baseline that silently shrinks is how a selected set poses as a
# complete one, which is the defect this module exists to correct.
#
# The causes are kept APART because they fail in different directions and at
# different prices. `one_sided` in particular clusters on the extremes — a book
# with no bid or no ask is overwhelmingly a 1c or 99c contract — so folding it
# into a generic "no quote" would quietly re-thin exactly the 3c/96c buckets
# where the inverted calibration curve lived.
_FUNNEL_KEYS = (
    "scanned",
    "unparseable",
    "no_probability",
    "no_quote",
    "one_sided",
    "crossed",
    "stale_quote",
    "recorded",
)


def _event_key(contract_id: str) -> str | None:
    """The (city, date, metric) family a strike belongs to, or None.

    Uses the shared scalar-bracket id so every leg of one weather event agrees on
    its family — the same key the CRPS scoreboard groups on. It is robust to
    negative-temperature strikes and the FX- prefix that a naive trailing split
    would mangle.
    """
    try:
        from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

        return scalar_bracket_event_id(contract_id)
    except Exception:
        return None


def build_observation_signals(
    *,
    contract_ids: Iterable[str],
    probability_for: Callable[[str], float | None],
    quote_for: Callable[[str], ObservedQuote | None],
    now: datetime,
    snapshot_key: str,
    max_quote_age_s: float = _MAX_QUOTE_AGE_S,
    prob_convention_basis: str | None = None,
) -> tuple[list[Signal], dict[str, int]]:
    """One observation ``Signal`` per scanned contract, plus an eligibility funnel.

    ``probability_for`` returns the model's COHERENT ladder probability of YES —
    the PAVA-projected value, not a fresh per-contract score, so the recorded
    ladder telescopes into a usable CDF. ``quote_for`` returns the installed
    two-sided quote as an :class:`ObservedQuote` (``None`` when nothing is
    installed at all).

    A quote is a TOUCH only if it passes both freshness bounds, and they are not
    two policies: the producer's ``fresh`` verdict is the AUTHORITY on whether
    the numbers are still the touch the book serves (the decision rows are
    gated on the same flag), and ``max_quote_age_s`` is a second, tighter bound
    on the age the producer reports — it exists because "still serveable" (900s
    on the paper book) is looser than "the market was there at this
    ``predicted_at``". An age that cannot be bounded (``None``, non-numeric) is
    refused, not waved through: a bound that is skipped when its input is
    missing is not a bound. All three failures are ``stale_quote`` in the funnel.

    Every returned signal is ``quantity=0`` and ``record_only=True``, so no PnL,
    fill or exposure path can act on one, and all strikes of an event share a
    ``snapshot_id`` so the ladder is a single observation rather than a sequence
    of unrelated ones. The snapshot identity is the CALLER's (it freezes one per
    event + forecast); this derives the id from the key it is handed and nothing
    else, so re-passing a frozen key re-derives the same ids.

    ``prob_convention_basis`` (migration 071) is the CALLER's attestation that
    ``probability_for`` returns P(YES) of each contract, the placed cell's mass.
    This builder cannot know where its injected lookup gets its numbers, so it
    declares nothing unless handed a basis. Undeclared observations land
    ``'unknown'`` in the ledger, which a scoring consumer refuses.
    """
    funnel = dict.fromkeys(_FUNNEL_KEYS, 0)
    out: list[Signal] = []
    # De-dupe defensively: a repeated contract id would otherwise produce two
    # observations for one strike in a single snapshot, double-weighting it.
    for cid in dict.fromkeys(contract_ids):
        funnel["scanned"] += 1
        event = _event_key(cid)
        if not event:
            funnel["unparseable"] += 1
            continue

        prob = probability_for(cid)
        if prob is None:
            # No forecast. Recording a neutral 0.5 here would inject an opinion
            # the model never held — `WeatherPredictionModel._no_prediction`
            # returns exactly that shape, and it must never enter a baseline.
            funnel["no_probability"] += 1
            continue

        quote = quote_for(cid)
        if quote is None:
            funnel["no_quote"] += 1
            continue
        bid, ask, observed_at, age_s, source, fresh = quote
        reason = _touch_defect(bid, ask)
        if reason is not None:
            funnel[reason] += 1
            continue
        # Storing `quote_observed_at` is not the same as enforcing it. A quote
        # hours old, recorded at its mid against a `predicted_at` of now, is
        # worse than no quote at all for an at-price calibration statistic: it
        # asserts a market that was not there. `quote_quality` keeps reporting
        # the INSTALLED numbers after the book has stopped serving them (its
        # `best_bid/ask` fall back to a synthetic touch), so the producer's
        # `fresh` verdict is checked first and is authoritative; the age cap is
        # the second bound, and it needs a number to bind.
        if not _is_fresh_touch(fresh, age_s, max_quote_age_s):
            funnel["stale_quote"] += 1
            continue

        # A convenience value, NOT the authority. `price_cents` is an int, so
        # every mid rule loses information on an odd spread: `//` tilts all of
        # them down, and round()'s half-to-even also tilts down whenever the
        # integer parts are even — which a fixed spread across a ladder makes
        # systematic rather than incidental. Rounding is merely the least-bad
        # of those; the exact touch is preserved in its own columns below, and
        # THAT is what an analysis must use.
        mid = int(round((bid + ask) / 2))

        metadata: dict[str, Any] = {
            "record_only": True,
            "snapshot_id": f"{event}@{snapshot_key}",
            # Uniform P(YES). The decision rows carry SIDE-RELATIVE confidence;
            # stamping forecast_prob explicitly keeps the ledger from having to
            # infer an orientation, which is how a NO-side book once recorded
            # Brier(p) 0.73-0.83 where Brier(1-p) was 0.15-0.19.
            "forecast_prob": float(prob),
            "quote_bid_cents": int(bid),
            "quote_ask_cents": int(ask),
            "quote_observed_at": observed_at,
            "quote_age_s": age_s,
            # Provenance, so the observation cohort stratifies by quote regime
            # exactly like the decision cohort (`_stamp_quote_metadata` writes
            # the same key there). `quote_basis` says what THIS row's touch is
            # based on — the installed fresh quote named by `source` — and a
            # producer-set basis is FINAL for the central stamp: it early-returns
            # on it instead of re-reading the book, so a sweep landing between
            # this stamp and a later pass can neither relabel a fresh touch
            # stale nor back-fill a stale one as fresh.
            "quote_source": source,
            "quote_basis": source,
            "spread_cents": int(ask) - int(bid),
            "observation": True,
        }
        if prob_convention_basis is not None:
            declare(metadata, ProbConvention.P_YES, prob_convention_basis)
        out.append(
            Signal(
                contract_id=cid,
                side=Side.YES,
                quantity=0,
                price_cents=mid,
                edge_cents=0,
                model_prob=float(prob),
                confidence=0.0,
                strategy="weather_baseline",
                domain="weather",
                # ONE timestamp for every observation in this pass. `created_at`
                # becomes the ledger's `predicted_at`, and a ladder whose legs
                # carry different ones cannot be reassembled into a CDF — which
                # is the state weather is in today: zero strikes of any event
                # share a predicted_at.
                created_at=now,
                metadata=metadata,
            )
        )
        funnel["recorded"] += 1

    return out, funnel


def is_recordable_touch(quote: ObservedQuote, max_quote_age_s: float = _MAX_QUOTE_AGE_S) -> bool:
    """True when :func:`build_observation_signals` would record ``quote`` as a touch: two
    sided, not crossed, the producer's ``fresh`` verdict and a bounded age, by the same two
    predicates the builder applies. A caller that remembers touches for later use keeps
    exactly what the builder would have written."""
    return _touch_defect(quote.bid, quote.ask) is None and _is_fresh_touch(
        quote.fresh, quote.age_s, max_quote_age_s
    )


def _is_fresh_touch(fresh: Any, age_s: Any, max_age_s: float) -> bool:
    """The freshness predicate, in one place: producer says fresh AND a numeric,
    bounded age. ``bool`` is excluded from "numeric" for the same reason it is
    in :func:`_touch_defect` — a stray flag must not read as a 1-second age."""
    if fresh is not True:
        return False
    if not isinstance(age_s, (int, float)) or isinstance(age_s, bool):
        return False
    return age_s <= max_age_s


def _touch_defect(bid: Any, ask: Any) -> str | None:
    """The funnel key naming why this is not a usable touch, or None if it is.

    Returns a REASON rather than a bool so the caller can count causes apart.
    Kalshi quotes in 1-99, so a 0 bid means "no bid" and a 100 ask means "no
    ask" — a one-sided book, not a market, and one that occurs overwhelmingly on
    contracts already priced at an extreme. A crossed book (bid > ask) is
    refused rather than normalised: recording it would put a negative spread
    into the baseline.

    ``bool`` is a subclass of ``int``, so the explicit check keeps a stray flag
    from being stored as a 1c quote. Types are validated BEFORE any coercion —
    an ``int()`` applied first would silently truncate a float 3.9 to 3 and turn
    ``True`` into 1, defeating the guard it was meant to feed.
    """
    for v in (bid, ask):
        if not isinstance(v, int) or isinstance(v, bool):
            return "no_quote"
    if not (0 < bid < 100) or not (0 < ask < 100):
        return "one_sided"
    if bid > ask:
        return "crossed"
    return None
