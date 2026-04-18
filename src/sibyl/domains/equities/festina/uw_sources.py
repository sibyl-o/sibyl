"""Festina adapters for Unusual Whales-driven equity signals.

Three thin FileBackedSource subclasses that consume pre-computed
per-ticker scores from JSON artifacts. Scoring jobs that hit the UW API
and produce these artifacts are a separate follow-up — the adapters
don't care *how* the artifact was made, only that its shape matches
FileBackedSource's contract.

Half-life choices reflect the physics of each signal:

    insider        — officer/director buys stay informative for weeks,
                     so decay is slow (28d).
    dark_pool      — institutional flow prints move on a shorter cycle
                     but persist longer than intraday options (14d).
    options_flow   — unusual options activity is typically short-horizon
                     positioning around catalysts (7d).

All three emit readings as signed [-1, +1] magnitudes (default
FileBackedSource normalization). A production scoring job would produce
raw per-ticker signal values (e.g. net insider dollar flow, dark pool
accumulation score, options gamma-delta) that get min-max normalized
cross-sectionally by the adapter.
"""

from __future__ import annotations

from sibyl.trading.festina_sources._file_backed import FileBackedSource


class UWInsiderSource(FileBackedSource):
    """Officer/director net buying pressure from UW insider endpoint.

    Scoring job (TODO) should emit per-ticker net-insider-dollar-flow
    over a trailing window (90d is typical for value-investing use —
    matches the panel consultation's recommendation). Positive values
    indicate net buying.
    """

    name = "insider"
    halflife_days = 28.0


class UWDarkPoolSource(FileBackedSource):
    """Dark-pool accumulation signal from UW dark pool endpoint.

    Scoring job (TODO) should emit per-ticker dark-pool-print-imbalance
    (bullish vs bearish prints) summed over a trailing window. Dark pool
    flow is read as institutional positioning ahead of public-market
    moves.
    """

    name = "dark_pool"
    halflife_days = 14.0


class UWOptionsFlowSource(FileBackedSource):
    """Unusual options activity signal from UW options flow endpoint.

    Scoring job (TODO) should emit per-ticker net-gamma-weighted-flow or
    similar, summed over a trailing 5-10 trading-day window. Options
    flow decays fastest of the three because it's driven by catalysts
    (earnings, macro events) on a days-to-weeks horizon.
    """

    name = "options_flow"
    halflife_days = 7.0
