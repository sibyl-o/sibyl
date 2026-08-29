"""The unselected observation set — weather's missing market baseline.

Weather writes a ledger row for every contract that cleared ``min_edge_cents``.
That is a selection on DISAGREEMENT WITH THE MARKET, so any statistic computed
about the market on those rows returns the selection rule rather than the market.
Measured 2026-08-29 across 4,575 settled rows: contracts the market quoted at 3c
resolved YES 63.6% of the time and contracts quoted at 96c resolved YES 0.0% — an
exactly inverted calibration curve, and a t=15.57 "skill" against it. Both were
artifacts. Neither survived contact with the question "what set is this?".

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
from typing import Any

from sibyl.markets.base import Side
from sibyl.trading.signal import Signal

__all__ = ["build_observation_signals"]

# What a scanned contract can fail to become, and why. Reported rather than
# dropped: a baseline that silently shrinks is how a selected set poses as a
# complete one, which is the defect this module exists to correct.
_FUNNEL_KEYS = ("scanned", "unparseable", "no_probability", "no_quote", "recorded")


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
    quote_for: Callable[[str], tuple[int, int, datetime] | None],
    now: datetime,
) -> tuple[list[Signal], dict[str, int]]:
    """One observation ``Signal`` per scanned contract, plus an eligibility funnel.

    ``probability_for`` returns the model's COHERENT ladder probability of YES —
    the PAVA-projected value, not a fresh per-contract score, so the recorded
    ladder telescopes into a usable CDF. ``quote_for`` returns the raw two-sided
    touch ``(bid, ask, observed_at)``.

    Every returned signal is ``quantity=0`` and ``record_only=True``, so no PnL,
    fill or exposure path can act on one, and all strikes of an event share a
    ``snapshot_id`` so the ladder is a single observation rather than a sequence
    of unrelated ones.
    """
    funnel = dict.fromkeys(_FUNNEL_KEYS, 0)
    out: list[Signal] = []
    stamp = now.isoformat()

    for cid in contract_ids:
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
        bid, ask, observed_at = quote
        if not _usable_touch(bid, ask):
            funnel["no_quote"] += 1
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
            "snapshot_id": f"{event}@{stamp}",
            # Uniform P(YES). The decision rows carry SIDE-RELATIVE confidence;
            # stamping forecast_prob explicitly keeps the ledger from having to
            # infer an orientation, which is how a NO-side book once recorded
            # Brier(p) 0.73-0.83 where Brier(1-p) was 0.15-0.19.
            "forecast_prob": float(prob),
            "quote_bid_cents": int(bid),
            "quote_ask_cents": int(ask),
            "quote_observed_at": observed_at,
            "spread_cents": int(ask) - int(bid),
            "observation": True,
        }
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


def _usable_touch(bid: Any, ask: Any) -> bool:
    """A two-sided, uncrossed, in-range touch — or it is not a market.

    ``bool`` is a subclass of ``int``, so a stray flag would otherwise be stored
    as a 1c quote. A crossed book (bid > ask) is refused rather than normalised:
    recording it would put a negative spread into the baseline, and the cost of
    dropping a real-but-crossed quote is one missing observation, while the cost
    of accepting one is a baseline that cannot be trusted.
    """
    if not _cent(bid) or not _cent(ask):
        return False
    return int(bid) <= int(ask)


def _cent(v: Any) -> bool:
    """A contract price in cents: a real int, strictly inside (0, 100).

    ``bool`` is a subclass of ``int``, so without the explicit check a stray flag
    would be stored as a 1c quote.
    """
    return isinstance(v, int) and not isinstance(v, bool) and 0 < v < 100
