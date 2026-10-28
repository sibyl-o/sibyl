"""The helpers the catalog rules share (#2716): one module, imported by each rule module
that uses it, so its CODE joins the identity of exactly those rules
(:func:`~sibyl.research.hunt.rule_package_imports`). Read through the package
(:mod:`sibyl.research.hunt_rules`) for the semantics every entry shares."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import datetime

from sibyl.research.hunt import DecisionRow, Snapshot, SpecRefused


def two_sided(q: Snapshot) -> bool:
    """The sandbox's ``two_sided``: ``yes_bid >= 1 AND yes_ask <= 99 AND yes_ask > yes_bid``."""
    return (
        q.yes_bid is not None and q.yes_ask is not None
        and q.yes_bid >= 1 and q.yes_ask <= 99 and q.yes_ask > q.yes_bid
    )  # fmt: skip


_THRESHOLD = re.compile(r"T\d+(?:\.\d+)?")


def is_threshold_strike(ticker: str) -> bool:
    """A Kalshi threshold (``T``) strike: the ticker's LAST ``-`` segment, after at least
    two others, is ``T<number>`` (``KXHIGHCHI-26OCT21-T74``). The letter says nothing about
    the tail's direction (``T74`` can be "73 or below"): both tails match."""
    parts = ticker.split("-")
    return len(parts) >= 3 and _THRESHOLD.fullmatch(parts[-1]) is not None


def _close(row: DecisionRow) -> datetime:
    raw = row.features.get("close_ts")
    if raw is None:
        raise SpecRefused(
            f"band_ttc_side: decision {row.decision_id} has neither features['ttc_h']"
            f"[{row.ticker!r}] nor features['close_ts'] (the view must stamp each"
            " decision's time to close)"
        )
    if isinstance(raw, datetime):
        t = raw
    else:
        try:
            if not isinstance(raw, str):
                raise ValueError(raw)
            t = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            raise SpecRefused(
                f"band_ttc_side: features['close_ts'] {raw!r} is not an ISO timestamp"
            ) from None
    if t.tzinfo is None:
        raise SpecRefused(f"band_ttc_side: features['close_ts'] {raw!r} has no zone")
    return t


def ttc_hours(row: DecisionRow) -> float:
    """The decision's time to close in hours. The view's OWN ``features["ttc_h"][ticker]``
    when it stamps one (weather: the sandbox's ``ttc_h``, the quantity the generator's kill
    query bands; one derivation, so the rule and the query agree by construction), else
    ``features["close_ts"]`` minus the visible quote's ``observed_at``. A ``ttc_h`` that is
    not a ticker -> hours mapping, or whose value for this ticker is not a finite number,
    refuses the run; another ticker's entry is never read. Neither: refuses the run."""
    by_ticker = row.features.get("ttc_h")
    if by_ticker is not None:
        if not isinstance(by_ticker, Mapping):
            raise SpecRefused(
                f"band_ttc_side: decision {row.decision_id} features['ttc_h'] {by_ticker!r}"
                " is not a mapping of ticker -> hours"
            )
        if row.ticker in by_ticker:
            raw = by_ticker[row.ticker]
            real = isinstance(raw, int | float) and not isinstance(raw, bool)
            if not (real and math.isfinite(raw)):
                raise SpecRefused(
                    f"band_ttc_side: decision {row.decision_id} features['ttc_h']"
                    f"[{row.ticker!r}] {raw!r} is not a finite number of hours"
                )
            return float(raw)
    return (_close(row) - row.quote.observed_at).total_seconds() / 3600.0
