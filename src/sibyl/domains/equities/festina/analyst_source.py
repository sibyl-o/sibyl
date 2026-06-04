"""Festina source adapter for analyst-consensus revision momentum (#43.2).

Reads a JSON artifact with pre-computed per-ticker revision-delta scores
and emits SignalValues with a 21-day half-life. Analyst consensus moves
slower than flow signals (insider buys decay over weeks too) but faster
than fundamentals — 21d is the midpoint between insider 28d and
options_flow 7d.

Scoring methodology — analyst revision momentum:

    score = (lastMonthAvgPriceTarget - lastQuarterAvgPriceTarget)
            / lastQuarterAvgPriceTarget

If analysts have been raising their targets over the last month versus
the trailing quarter, the score is positive (bullish revision). If
they've been lowering, negative. This factor is well-documented in the
equity factor literature (e.g. Bouchaud, Ciliberti, Landier, Simon
"Black was right" 2017) as one of the strongest single-factor signals
in the analyst space.

Source data: FMP ``/stable/price-target-summary`` via
:class:`sibyl.domains.equities.data.price_target_fetcher.PriceTargetFetcher`.

Default DEFAULT_WEIGHTS["analyst"] = 0.10 — slotted between
fundamentals/options_flow (0.09) and dark_pool (0.12).
"""

from __future__ import annotations

from sibyl.trading.festina.sources._file_backed import FileBackedSource


class AnalystSource(FileBackedSource):
    """SignalSource adapter for analyst-revision-momentum readings.

    Expects an artifact with raw per-ticker revision-delta values
    (signed, magnitude bounded ~[-0.5, +0.5] for normal universes).
    Normalized to signed [-1, +1] via cross-sectional min-max by the
    base class — the top decile of revision strength lands near +1, the
    bottom near -1.
    """

    name = "analyst"
    halflife_days = 21.0
