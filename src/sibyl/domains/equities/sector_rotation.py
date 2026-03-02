"""Kalshi-to-Sector-ETF rotation signal generator (Pillar 2).

Maps CME FedWatch / Kalshi-derived FOMC rate probabilities to sector ETF
weight deltas, enabling macro-driven rotation across SPDR sector ETFs.

The signal decomposition follows three orthogonal macro factors:

    1. Rate sensitivity  — rate cycle direction (cut vs hike probabilities)
    2. CPI sensitivity   — inflation surprise direction (above/below consensus)
    3. GDP sensitivity   — growth surprise direction (beat/miss)

Sensitivity scores are calibrated from the historical response of GICS sectors
to monetary policy shifts, broadly consistent with:

    Diercks, Katz & Wright (2026) "Kalshi and the Rise of Macro Markets"
    NBER / Federal Reserve Working Paper 34702.

Usage:
    from sibyl.domains.equities.sector_rotation import (
        KalshiSectorSignalGenerator,
        SectorRotationConfig,
    )
    from sibyl.domains.economics.data.fedwatch_fetcher import FedWatchFetcher

    fetcher = FedWatchFetcher()
    fedwatch = fetcher.get_fedwatch()

    gen = KalshiSectorSignalGenerator()
    signals = gen.generate_signals(fedwatch, cpi_surprise_prob=0.35, gdp_beat_prob=0.60)
    alloc  = gen.allocate(signals, SectorRotationConfig())
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sibyl.domains.economics.data.fedwatch_fetcher import FedWatchData

logger = logging.getLogger(__name__)

NAN = float("nan")


# ---------------------------------------------------------------------------
# Constants — sector map and sensitivity matrices
# ---------------------------------------------------------------------------

#: GICS sector → SPDR ETF ticker.
SECTOR_ETF_MAP: dict[str, str] = {
    "Technology": "XLK",
    "Financials": "XLF",
    "Health Care": "XLV",
    "Consumer Discretionary": "XLY",
    "Consumer Staples": "XLP",
    "Energy": "XLE",
    "Industrials": "XLI",
    "Materials": "XLB",
    "Real Estate": "XLRE",
    "Utilities": "XLU",
    "Communication Services": "XLC",
}

#: Rate-cut sensitivity per ETF.
#:
#: Positive = benefits from rate cuts (lower rates ↑ valuations / funding).
#: Negative = benefits from rate hikes (spreads, net-interest margin).
#: Zero     = rate-neutral.
#:
#: Calibration sources:
#:   - XLRE/XLU: high duration, strong inverse rate sensitivity (Cohen 2022).
#:   - XLF: net-interest-margin expansion on hikes → negative cut sensitivity.
#:   - XLY/XLK: moderate benefit from easing via consumer credit and tech multiples.
#:   - XLP: mild negative (defensive rotation out of staples during easing).
#:   - XLI: mild positive (cheap credit boosts capex).
#:   - XLC: slight positive (ad-spend uplift, growth multiple expansion).
RATE_SENSITIVITY: dict[str, float] = {
    "XLK": 0.3,
    "XLF": -0.6,   # Hike beneficiary → cut is negative
    "XLV": 0.0,
    "XLY": 0.5,
    "XLP": -0.2,
    "XLE": 0.0,
    "XLI": 0.2,
    "XLB": 0.0,
    "XLRE": 0.8,
    "XLU": 0.7,
    "XLC": 0.1,
}

#: CPI surprise sensitivity per ETF.
#:
#: Positive = benefits from higher-than-expected inflation.
#: Negative = hurt by high inflation.
#: Values absent from the dict default to 0.0.
CPI_SENSITIVITY: dict[str, float] = {
    "XLE": 0.4,    # Energy = direct commodity inflation pass-through
    "XLB": 0.3,    # Materials = commodity price-setter
    "XLK": -0.1,   # Tech: rate-hike risk from hot CPI
    "XLRE": -0.3,  # Real estate: hot CPI → hike risk
    "XLU": -0.2,   # Utilities: rate pressure from inflation
}

#: GDP beat sensitivity per ETF.
#:
#: Positive = benefits from above-consensus growth.
#: Negative = hurt by strong growth (defensive rotation out).
#: Values absent from the dict default to 0.0.
GDP_SENSITIVITY: dict[str, float] = {
    "XLY": 0.5,    # Consumer discretionary: direct income/spend uplift
    "XLI": 0.5,    # Industrials: capex / manufacturing demand
    "XLK": 0.3,    # Tech: enterprise spending, revenue multiple support
    "XLP": -0.3,   # Staples: growth rotation out of defensives
    "XLU": -0.3,   # Utilities: same
}


# ---------------------------------------------------------------------------
# Config dataclass
# ---------------------------------------------------------------------------


@dataclass
class SectorRotationConfig:
    """Configuration for the sector ETF allocation step.

    Attributes:
        total_allocation: Dollar amount to deploy across sector ETFs.
        max_single_sector_pct: Maximum fraction of total allocation for any
            one ETF (enforced as a hard cap after signal normalisation).
        min_position: Minimum dollar amount for any individual position;
            positions below this threshold are dropped.
        rebalance_day: Day-of-week for weekly rebalancing (lowercase, e.g.
            "friday").  Currently informational — the caller is responsible
            for scheduling.
        crisis_regime_flat: When True, the allocator returns an empty dict
            (all cash) if the caller signals a crisis regime.
    """

    total_allocation: float = 15_000.0
    max_single_sector_pct: float = 0.30
    min_position: float = 1_000.0
    rebalance_day: str = "friday"
    crisis_regime_flat: bool = True


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------


class KalshiSectorSignalGenerator:
    """Map Kalshi/FedWatch FOMC probabilities to sector ETF weight deltas.

    The generator decomposes the macro environment into three orthogonal
    factors and combines their sector-specific sensitivities into a single
    weight delta per ETF.  The deltas are then normalised to [-1, 1].

    Monetary policy signal:
        ``rate_signal = any_cut_prob - 0.5``
        Positive when cuts are more likely than 50/50; negative when hikes
        dominate.  Source: first upcoming FOMC meeting from FedWatchData.

    CPI signal:
        ``cpi_signal = cpi_surprise_prob - 0.5``
        Positive when a higher-than-consensus print is more likely.

    GDP signal:
        ``gdp_signal = gdp_beat_prob - 0.5``
        Positive when above-consensus growth is more likely.

    Final weight delta per ETF::

        delta_i = r_i * rate_signal + c_i * cpi_signal + g_i * gdp_signal

    where r_i, c_i, g_i are the rate, CPI, and GDP sensitivities from the
    corresponding class-level dicts.

    Reference:
        Diercks, Katz & Wright (2026) "Kalshi and the Rise of Macro Markets".
        NBER / Federal Reserve Working Paper 34702.

    Example:
        >>> from sibyl.domains.economics.data.fedwatch_fetcher import FedWatchFetcher
        >>> fetcher = FedWatchFetcher()
        >>> data = fetcher.get_fedwatch()
        >>> gen = KalshiSectorSignalGenerator()
        >>> signals = gen.generate_signals(data)
        >>> print(signals)  # {'XLK': 0.21, 'XLRE': 0.57, ...}
    """

    # Expose the module-level dicts as class attributes so callers can read /
    # override them via subclassing.
    SECTOR_ETF_MAP: dict[str, str] = SECTOR_ETF_MAP
    RATE_SENSITIVITY: dict[str, float] = RATE_SENSITIVITY
    CPI_SENSITIVITY: dict[str, float] = CPI_SENSITIVITY
    GDP_SENSITIVITY: dict[str, float] = GDP_SENSITIVITY

    # All ETFs we operate on (ordered for reproducibility).
    _TICKERS: list[str] = sorted(SECTOR_ETF_MAP.values())

    # ------------------------------------------------------------------ #
    #  Signal generation                                                   #
    # ------------------------------------------------------------------ #

    def generate_signals(
        self,
        fedwatch: FedWatchData,
        cpi_surprise_prob: float = 0.5,
        gdp_beat_prob: float = 0.5,
    ) -> dict[str, float]:
        """Compute normalised weight deltas for each sector ETF.

        Args:
            fedwatch: FedWatchData object containing upcoming FOMC meeting
                probabilities.  Uses the first meeting's ``any_cut_prob``
                as the rate signal anchor.
            cpi_surprise_prob: Probability [0, 1] of a CPI print above the
                Street consensus.  Defaults to 0.5 (no signal).
            gdp_beat_prob: Probability [0, 1] of a GDP print above consensus.
                Defaults to 0.5 (no signal).

        Returns:
            Dict mapping ETF ticker → weight delta in [-1, 1].  A positive
            delta indicates the macro environment favours overweighting that
            sector; negative indicates underweighting.  Returns a zero-signal
            dict (all 0.0) if FedWatchData has no meetings.
        """
        nm = fedwatch.next_meeting
        if nm is None:
            logger.warning(
                "FedWatchData has no meeting probabilities — returning zero signals"
            )
            return {t: 0.0 for t in self._TICKERS}

        rate_signal = nm.any_cut_prob - 0.5
        cpi_signal = cpi_surprise_prob - 0.5
        gdp_signal = gdp_beat_prob - 0.5

        logger.debug(
            "Sector rotation macro factors",
            extra={
                "rate_signal": rate_signal,
                "cpi_signal": cpi_signal,
                "gdp_signal": gdp_signal,
                "any_cut_prob": nm.any_cut_prob,
                "cpi_surprise_prob": cpi_surprise_prob,
                "gdp_beat_prob": gdp_beat_prob,
            },
        )

        raw: dict[str, float] = {}
        for ticker in self._TICKERS:
            r_sens = self.RATE_SENSITIVITY.get(ticker, 0.0)
            c_sens = self.CPI_SENSITIVITY.get(ticker, 0.0)
            g_sens = self.GDP_SENSITIVITY.get(ticker, 0.0)

            raw[ticker] = (
                r_sens * rate_signal
                + c_sens * cpi_signal
                + g_sens * gdp_signal
            )

        return self._normalize(raw)

    # ------------------------------------------------------------------ #
    #  Probability momentum                                                #
    # ------------------------------------------------------------------ #

    def compute_probability_momentum(
        self,
        current: FedWatchData,
        previous: FedWatchData,
    ) -> float:
        """Return the change in cut probability between two FedWatch snapshots.

        A positive value indicates that markets have shifted toward easing since
        the previous snapshot (bullish for rate-sensitive sectors); negative
        indicates a hawkish shift.

        Args:
            current: The latest FedWatchData snapshot.
            previous: An earlier FedWatchData snapshot to compare against.

        Returns:
            ``current.any_cut_prob - previous.any_cut_prob`` for the first
            upcoming meeting.  Returns NAN if either snapshot lacks meetings.
        """
        curr_nm = current.next_meeting
        prev_nm = previous.next_meeting

        if curr_nm is None or prev_nm is None:
            logger.warning(
                "Cannot compute probability momentum — missing meeting data",
                extra={
                    "current_has_meetings": curr_nm is not None,
                    "previous_has_meetings": prev_nm is not None,
                },
            )
            return NAN

        momentum = curr_nm.any_cut_prob - prev_nm.any_cut_prob
        logger.debug(
            "Probability momentum",
            extra={
                "momentum": momentum,
                "current_cut_prob": curr_nm.any_cut_prob,
                "previous_cut_prob": prev_nm.any_cut_prob,
            },
        )
        return momentum

    # ------------------------------------------------------------------ #
    #  Dollar allocation                                                   #
    # ------------------------------------------------------------------ #

    def allocate(
        self,
        signals: dict[str, float],
        config: SectorRotationConfig,
        *,
        crisis_regime: bool = False,
    ) -> dict[str, float]:
        """Convert weight deltas to dollar allocations.

        Only sectors with a strictly positive weight delta receive capital.
        Positions are capped by ``config.max_single_sector_pct`` and any
        position below ``config.min_position`` is dropped.

        The remaining positive-delta tickers are allocated proportionally to
        their signal magnitude so that the total allocation sums to
        ``config.total_allocation`` (subject to the cap and min-position
        filters).

        Args:
            signals: Dict[etf_ticker, weight_delta] as returned by
                ``generate_signals()``.
            config: Allocation parameters.
            crisis_regime: If *True* and ``config.crisis_regime_flat`` is
                *True*, returns an empty dict (full cash allocation).

        Returns:
            Dict mapping ETF ticker → dollar amount to allocate.  Empty dict
            if no sectors pass the positive-signal filter (or in crisis mode).
        """
        if crisis_regime and config.crisis_regime_flat:
            logger.info("Crisis regime active — sector rotation returning full cash")
            return {}

        # Filter to positive-signal sectors only
        positive: dict[str, float] = {
            ticker: delta
            for ticker, delta in signals.items()
            if delta > 0.0
        }

        if not positive:
            logger.info(
                "No positive sector rotation signals — no allocation generated"
            )
            return {}

        total_weight = sum(positive.values())
        if total_weight <= 0.0:
            return {}

        max_per_sector = config.total_allocation * config.max_single_sector_pct

        # First pass: proportional allocation with cap
        raw_alloc: dict[str, float] = {}
        for ticker, delta in positive.items():
            raw_alloc[ticker] = min(
                (delta / total_weight) * config.total_allocation,
                max_per_sector,
            )

        # Drop positions below min_position
        filtered: dict[str, float] = {
            ticker: amt
            for ticker, amt in raw_alloc.items()
            if amt >= config.min_position
        }

        if not filtered:
            logger.warning(
                "All sector allocations fell below min_position threshold",
                extra={"min_position": config.min_position},
            )
            return {}

        # Rescale so total equals config.total_allocation (best-effort after caps)
        allocated_total = sum(filtered.values())
        if allocated_total > 0.0:
            scale = min(1.0, config.total_allocation / allocated_total)
            filtered = {
                ticker: amt * scale for ticker, amt in filtered.items()
            }

        logger.info(
            "Sector rotation allocation complete",
            extra={
                "n_sectors": len(filtered),
                "total_deployed": sum(filtered.values()),
                "tickers": list(filtered.keys()),
            },
        )
        return filtered

    # ------------------------------------------------------------------ #
    #  Internal helpers                                                    #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _normalize(raw: dict[str, float]) -> dict[str, float]:
        """Normalise weight deltas so the maximum absolute value is 1.0.

        If all raw values are zero (or the dict is empty) the original dict
        is returned unchanged.

        Args:
            raw: Unnormalised weight deltas keyed by ETF ticker.

        Returns:
            Normalised dict with max(|delta|) == 1.0, or the original dict
            if the scale factor is zero.
        """
        if not raw:
            return raw
        max_abs = max(abs(v) for v in raw.values())
        if max_abs == 0.0:
            return raw
        return {ticker: v / max_abs for ticker, v in raw.items()}
