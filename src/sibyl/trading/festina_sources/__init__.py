"""Festina signal source adapters.

Each source adapter implements the `SignalSource` protocol below, producing
per-ticker `SignalValue`s that the `ConvictionComposite` blends into a
conviction score. Adapters are source-specific — they own the magnitude
normalization, staleness decay, and acceleration window appropriate to
the physics of their signal (insider activity decays over weeks, options
flow decays over days, etc.).

Canonical source names (keys in `FestinaConfig.weights`):

    equities_v7    — Sibyl's LightGBM LambdaRank factor model (primary).
    accumulation   — A/D line-based institutional flow proxy.
    dark_pool      — UW dark pool prints.
    analyst        — Consensus + revision momentum.
    options_flow   — UW unusual options activity.
    fundamentals   — FMP fundamental scores.
    insider        — UW insider activity (officers/directors).

Adapters live in sibling modules (one per source):

    equities_v7_source.py
    accumulation_source.py
    dark_pool_source.py
    ...

Not implemented yet — see ADR-002 Session 2 work items.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from sibyl.trading.festina import SignalValue


@runtime_checkable
class SignalSource(Protocol):
    """Contract every Festina signal source adapter implements.

    Implementations must be deterministic: calling `fetch` with the same
    `(tickers, as_of)` twice must return equivalent SignalValues (fetched
    from the same point-in-time data). This is required for `festina_runs`
    reproducibility — a run should be replayable from stored inputs.
    """

    @property
    def name(self) -> str:
        """Source name matching a key in FestinaConfig.weights."""
        ...

    @property
    def halflife_days(self) -> float:
        """Half-life for the staleness decay applied to this source's readings.

        Different signals have different informational decay rates — insider
        buys stay informative for weeks, options flow decays in days. Each
        adapter sets its own half-life based on signal physics.
        """
        ...

    def fetch(
        self,
        tickers: list[str],
        as_of: datetime,
    ) -> dict[str, SignalValue]:
        """Produce a reading per ticker for this source at `as_of`.

        Args:
            tickers: Tickers to score. Adapters may return a subset if
                coverage is thin (e.g. UW insider only returns names with
                recent activity). Missing tickers are handled by the
                composite's `missing_source_policy`.
            as_of: Point-in-time the readings should reflect. Adapters
                must not leak future data — this is a hard correctness
                requirement for backtests and weight-tuning feedback
                loops.

        Returns:
            dict {ticker: SignalValue} for every ticker this source
            produced a reading for. May be a strict subset of `tickers`.
        """
        ...


__all__ = ["SignalSource"]
