"""Festina source adapter for Sibyl's Equities v7 LambdaRank model.

Reads pre-computed LambdaRank scores from a JSON artifact written by a
scoring job (`sibyl score-equities-v7 --out ...`). The adapter is
read-only; scoring is a separate concern so `sibyl festina run` stays
sub-second and can be rerun without re-invoking the model.

Why 30-day half-life: Equities v7 is a cross-sectional factor model
whose inputs (fundamentals, 252d momentum, quality composites) turn
over slowly. Sharper decay would over-penalize a weekly-scoring cadence
that is already matched to the signal's natural update frequency.
"""

from __future__ import annotations

from sibyl.trading.festina.sources._file_backed import FileBackedSource


class EquitiesV7Source(FileBackedSource):
    """SignalSource adapter for Equities v7 predictions on disk.

    Magnitude: raw LambdaRank scores are unbounded; we min-max normalize
    across the artifact universe to signed [-1, +1] (top of universe
    always hits +1, bottom -1, regardless of which subset Festina asks
    for in a given run).

    Acceleration: cross-sectional z-score of per-ticker magnitude delta
    vs the previous run. New-to-universe tickers get 0.0 (can't
    distinguish "new" from "no observable change").
    """

    name = "equities_v7"
    halflife_days = 30.0
