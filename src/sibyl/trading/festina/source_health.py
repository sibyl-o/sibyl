"""Content-degeneracy guard for Festina source artifacts.

A fresh source artifact that scores every ticker with the SAME value is the insider
dead-constant failure class (#998): it passes every mtime/as_of freshness check yet
carries no cross-sectional signal, so the composite silently treats it as a flat
anchor. Both Festina guardians (the data-freshness alert and the festina audit) check
timestamps only, never content — so the insider constant survived for weeks. This
makes the degeneracy visible at write time, the generalization of the insider fix to
every source.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class DegeneracyReport:
    n: int  # total tickers scored
    n_finite: int  # tickers with a finite numeric score
    n_unique: int  # distinct finite values (the cross-sectional spread)
    degenerate: bool


def score_degeneracy(
    scores: Mapping[str, float],
    *,
    min_universe: int = 50,
    round_ndigits: int = 9,
) -> DegeneracyReport:
    """Flag a large universe that collapses to <= 1 distinct finite value.

    ``degenerate`` is True when there are >= ``min_universe`` tickers but they carry at
    most one distinct finite value — the dead-constant signature. Non-finite values
    (NaN/inf) and bools are excluded from the uniqueness count, so an all-NaN artifact
    over a large universe is also degenerate (``n_unique == 0``). Below ``min_universe``
    tickers we never flag: a genuinely tiny universe can legitimately share a value.
    """
    n = len(scores)
    finite = [
        round(float(v), round_ndigits)
        for v in scores.values()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    ]
    n_unique = len(set(finite))
    degenerate = n >= min_universe and n_unique <= 1
    return DegeneracyReport(n=n, n_finite=len(finite), n_unique=n_unique, degenerate=degenerate)
