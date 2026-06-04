"""Festina source adapter for value/quality fundamentals (#43.3).

Reads a JSON artifact with pre-computed per-ticker fundamentals scores
and emits SignalValues with a 90-day half-life. Fundamentals decay
*much* more slowly than any other Festina source — companies don't
change their balance sheets weekly. 90d matches the typical FMP
quarterly-update cadence: a fresh artifact stays informative until the
next 10-Q lands.

Scoring methodology — value + quality composite:

    score = 0.6 * fcf_yield_ttm + 0.4 * roe_ttm

FCF yield = free cash flow / market cap. Top decile of the universe
lands at the highest yield (cheapest cash-flow producers). ROE is
included to upweight quality alongside value — pure value tilts get
crushed in regimes where low FCF yield is correlated with structural
decline (cigar-butt trap).

Source data: FMP ``/stable/ratios?period=annual`` via the existing
:class:`sibyl.domains.equities.data.fmp_value_fetcher.FMPValueFetcher`
(which exposes ``fmp_fcf_yield_ttm`` + ``fmp_roe_ttm`` among ~25 other
value features).

Default DEFAULT_WEIGHTS["fundamentals"] = 0.09 — tied with
options_flow (0.09) and just above insider (0.08) in the production composite.
"""

from __future__ import annotations

from sibyl.trading.festina.sources._file_backed import FileBackedSource


class FundamentalsSource(FileBackedSource):
    """SignalSource adapter for value+quality fundamentals readings.

    Expects an artifact with raw composite scores (FCF yield-weighted,
    typically [-0.10, +0.30] range). Cross-sectional min-max normalizes
    to signed [-1, +1] — the top decile (highest yield + ROE) lands
    near +1, the bottom near -1 (structurally weak / overvalued).
    """

    name = "fundamentals"
    halflife_days = 90.0
