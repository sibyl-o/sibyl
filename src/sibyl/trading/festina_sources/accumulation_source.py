"""Festina source adapter for accumulation / distribution (A/D) flow.

Reads a JSON artifact with pre-computed per-ticker A/D line values,
normalizes to signed [-1, +1] by min-max, and emits SignalValues with
a 14-day half-life (A/D signals decay faster than factor models — flow
is by construction a short-horizon signal).

Artifact source: either a lightweight `sibyl score-accumulation` job
(not yet implemented) that computes A/D from OHLCV history, or an
upstream flow dataset (e.g. Festina-Lente's accumulation tracker).

Festina-Lente weighted A/D at 0.37 — the highest weight in the original
six-source composite — because institutional flow is believed to lead
fundamentals. Sibyl's default weighting is lower (0.20) because we add
Equities v7 as an independent first-class signal, but the weight-tuning
methodology (docs/festina/weight-tuning-methodology.md) will refit from
realized IC.
"""

from __future__ import annotations

from sibyl.trading.festina_sources._file_backed import FileBackedSource


class AccumulationSource(FileBackedSource):
    """SignalSource adapter for A/D-line-based institutional flow readings.

    Expects an artifact with raw per-ticker A/D values (cumulative money
    flow, arbitrary scale). Normalized to signed [-1, +1] via cross-
    sectional min-max — the top 10% of the universe (strongest
    accumulation) lands near +1, the bottom (strongest distribution) near -1.
    """

    name = "accumulation"
    halflife_days = 14.0
