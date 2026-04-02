"""Quality screening for the equities domain (Pillar 3).

Implements a composite quality filter combining:
    - Profitability (ROIC >= threshold)
    - Financial health (Piotroski F-score)
    - Relative valuation (P/E vs sector median)
    - Cash generation (FCF yield positive)
    - Solvency (Altman Z-score)
    - Liquidity (current ratio)

A ticker passes the screen if it meets ALL six criteria.  A partial score
(0-6) is also emitted for tickers that narrowly miss, enabling downstream
ranking by quality tier.

References:
    Piotroski, J. D. (2000). Value investing: The use of historical financial
    statement information to separate winners from losers. Journal of
    Accounting Research, 38, 1–41.

    Frazzini, A., Kabiller, D., & Pedersen, L. H. (2018). Buffett's alpha.
    Financial Analysts Journal, 74(4), 35–55.

Usage:
    screen = QualityScreen()
    result = screen.screen(fundamentals, sector_median_pe=22.0)
    if result.passed:
        print("Qualifies for Pillar 3 strategy")

    # Universe-level screening with sector P/E comparison:
    rankings = screen.screen_universe(ticker_fundamentals, sector_map=sector_map)
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from statistics import median

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class QualityScreenConfig:
    """Threshold configuration for the quality screen.

    Attributes:
        min_roic: Minimum return on invested capital (decimal, e.g. 0.12 = 12%).
        min_piotroski: Minimum Piotroski F-score (0–9 integer scale).
        max_pe_vs_sector: Maximum allowed ratio of ticker P/E to sector median
            P/E.  1.0 means the ticker must trade at or below sector median.
        min_fcf_yield: Minimum free-cash-flow yield (decimal). Default 0.0
            enforces positive FCF.
        min_altman_z: Minimum Altman Z-score.  Values below ~1.81 signal
            financial distress; 2.5 is a conservative safe zone.
        min_current_ratio: Minimum current ratio (current assets / current
            liabilities).
    """

    min_roic: float = 0.12
    min_piotroski: int = 6
    max_pe_vs_sector: float = 1.0
    min_fcf_yield: float = 0.0
    min_altman_z: float = 2.5
    min_current_ratio: float = 1.0


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


@dataclass
class QualityResult:
    """The outcome of screening a single ticker against quality criteria.

    Attributes:
        passed: True only if ALL six criteria are met.
        score: Count of individual criteria passed (0-6).  Useful for ranking
            near-misses or building a quality-tier signal.
        criteria: Per-criterion pass/fail flags, keyed by criterion name.
        details: Raw metric values used for each criterion.  NaN where the
            underlying data was unavailable.
    """

    passed: bool
    score: float
    criteria: dict[str, bool] = field(default_factory=dict)
    details: dict[str, float] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Screen
# ---------------------------------------------------------------------------

_NAN = float("nan")

# Alternate key aliases: the fundamentals dict may come from the raw fetcher
# (camelCase / short names) or from the extractor (snake_case / long names).
_KEY_ALIASES: dict[str, list[str]] = {
    "roic": ["roic"],
    "piotroski_f": ["piotroski_f_score", "piotroski_f", "piotroskiScore"],
    "pe": ["pe_ratio", "pe"],
    "fcf_yield": ["fcf_yield"],
    "altman_z": ["altman_z_score", "altman_z", "altmanZScore"],
    "current_ratio": ["current_ratio"],
    # Supporting metrics for compute_piotroski_f():
    "roa": ["roa"],
    "revenue_growth_yoy": ["revenue_growth_yoy"],
    "debt_to_equity": ["debt_to_equity"],
    "gross_margin": ["gross_margin"],
}


def _get(fundamentals: dict, canonical: str) -> float:
    """Look up a metric with alias fallback, returning NaN if absent.

    Args:
        fundamentals: Flat dict of fundamental metrics.
        canonical: Canonical key name (see _KEY_ALIASES).

    Returns:
        Float value, or NaN if not found or not finite.
    """
    for alias in _KEY_ALIASES.get(canonical, [canonical]):
        val = fundamentals.get(alias)
        if val is not None:
            try:
                f = float(val)
                if math.isfinite(f):
                    return f
            except (TypeError, ValueError):
                continue
    return _NAN


class QualityScreen:
    """Composite quality filter for equity universe screening.

    Applies six independently configurable criteria.  Each criterion is
    evaluated independently; a NaN value for a metric counts as a *fail*
    for that criterion (conservative default).

    Args:
        config: Threshold configuration.  Defaults to ``QualityScreenConfig()``.
    """

    def __init__(self, config: QualityScreenConfig | None = None) -> None:
        self.config = config or QualityScreenConfig()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def screen(
        self,
        fundamentals: dict,
        sector_median_pe: float | None = None,
        prev_fundamentals: dict | None = None,
    ) -> QualityResult:
        """Screen a single ticker against all quality criteria.

        Key aliases are resolved automatically: the fundamentals dict may
        contain either fetcher-style names (e.g. ``altmanZScore``, ``pe``) or
        extractor-style names (e.g. ``altman_z_score``, ``pe_ratio``).

        The Piotroski F-score is read directly from ``piotroski_f_score`` /
        ``piotroski_f`` if present; otherwise it is computed from available
        supporting metrics via ``compute_piotroski_f()``.

        Args:
            fundamentals: Dict of fundamental metrics. Keys may follow either
                the raw-fetcher naming convention or the extractor convention.
            sector_median_pe: Pre-computed sector median P/E for relative
                valuation.  If None, the P/E criterion is evaluated against
                an absolute upper bound of ``config.max_pe_vs_sector * 30``
                (a reasonable market P/E proxy) with a warning.

        Returns:
            QualityResult with passed flag, score (0-6), and per-criterion
            details.
        """
        cfg = self.config
        criteria: dict[str, bool] = {}
        details: dict[str, float] = {}

        # --- 1. ROIC ---
        roic = _get(fundamentals, "roic")
        details["roic"] = roic
        criteria["roic"] = not math.isnan(roic) and roic >= cfg.min_roic

        # --- 2. Piotroski F-score ---
        pf_raw = _get(fundamentals, "piotroski_f")
        if math.isnan(pf_raw):
            pf_raw = float(
                self.compute_piotroski_f(fundamentals, prev_fundamentals)
            )
        details["piotroski_f"] = pf_raw
        criteria["piotroski_f"] = not math.isnan(pf_raw) and int(pf_raw) >= cfg.min_piotroski

        # --- 3. P/E vs sector median ---
        pe = _get(fundamentals, "pe")
        details["pe"] = pe
        if math.isnan(pe):
            # No P/E data — conservatively fail.
            criteria["pe_vs_sector"] = False
        elif sector_median_pe is not None and sector_median_pe > 0:
            pe_ratio = pe / sector_median_pe
            details["pe_vs_sector_ratio"] = pe_ratio
            criteria["pe_vs_sector"] = pe_ratio <= cfg.max_pe_vs_sector
        else:
            # No sector median — use a market-level proxy (30× as fallback).
            if sector_median_pe is None:
                logger.debug("sector_median_pe not provided; using absolute P/E threshold")
            absolute_cap = cfg.max_pe_vs_sector * 30.0
            criteria["pe_vs_sector"] = pe <= absolute_cap

        # --- 4. FCF yield ---
        fcf = _get(fundamentals, "fcf_yield")
        details["fcf_yield"] = fcf
        criteria["fcf_yield"] = not math.isnan(fcf) and fcf > cfg.min_fcf_yield

        # --- 5. Altman Z-score ---
        az = _get(fundamentals, "altman_z")
        details["altman_z"] = az
        criteria["altman_z"] = not math.isnan(az) and az >= cfg.min_altman_z

        # --- 6. Current ratio ---
        cr = _get(fundamentals, "current_ratio")
        details["current_ratio"] = cr
        criteria["current_ratio"] = not math.isnan(cr) and cr >= cfg.min_current_ratio

        passed = all(criteria.values())
        score = float(sum(criteria.values()))

        return QualityResult(
            passed=passed,
            score=score,
            criteria=criteria,
            details=details,
        )

    def screen_universe(
        self,
        ticker_fundamentals: dict[str, dict],
        sector_map: dict[str, str] | None = None,
    ) -> list[tuple[str, QualityResult]]:
        """Screen all tickers in a universe and return sorted quality results.

        Sector median P/E values are computed from the universe itself: for
        each GICS sector the median P/E of tickers in that sector is used as
        the comparison benchmark.

        Args:
            ticker_fundamentals: Mapping of ticker -> fundamentals dict.  Each
                fundamentals dict follows the same conventions as ``screen()``.
            sector_map: Optional mapping of ticker -> GICS sector name.  If
                provided, per-sector median P/E is computed and passed to each
                ticker's screen call.  Tickers absent from sector_map are
                screened without sector-relative P/E comparison.

        Returns:
            List of (ticker, QualityResult) tuples sorted by score descending.
            All tickers are included regardless of pass/fail.
        """
        sector_median_pes: dict[str, float] = {}
        if sector_map:
            sector_median_pes = self._compute_sector_medians(
                ticker_fundamentals,
                sector_map,
            )

        results: list[tuple[str, QualityResult]] = []
        for ticker, fundamentals in ticker_fundamentals.items():
            sector = sector_map.get(ticker) if sector_map else None
            med_pe = sector_median_pes.get(sector) if sector else None
            result = self.screen(fundamentals, sector_median_pe=med_pe)
            results.append((ticker, result))

        results.sort(key=lambda x: x[1].score, reverse=True)
        n_passed = sum(1 for _, r in results if r.passed)
        logger.info(
            "Quality screen: %d/%d tickers pass all criteria",
            n_passed,
            len(results),
        )
        return results

    # ------------------------------------------------------------------
    # Static helpers
    # ------------------------------------------------------------------

    @staticmethod
    def compute_piotroski_f(
        fundamentals: dict,
        prev_fundamentals: dict | None = None,
    ) -> int:
        """Compute a Piotroski F-score from available fundamental data.

        Implements all nine Piotroski (2000) criteria.  When ``prev_fundamentals``
        is provided (prior quarter), criteria F5-F8 can be evaluated directly
        instead of defaulting to 0.

        Criteria:
            Profitability (F1-F4):
                F1. ROA > 0
                F2. Operating cash flow > 0 (proxy: fcf_yield > 0)
                F3. Delta ROA > 0 (proxy: revenue_growth_yoy > 0)
                F4. Cash flow > ROA (proxy: fcf_yield > roa)

            Leverage / liquidity (F5-F6):
                F5. Delta leverage < 0 (debt_to_equity declining)
                F6. Delta current ratio > 0

            Efficiency (F7-F9):
                F7. No new shares (revenue_per_share not declining while revenue grows)
                F8. Delta gross margin > 0
                F9. Delta asset turnover > 0 (proxy: revenue_growth_yoy > 0)

        Args:
            fundamentals: Dict of current-period metrics.
            prev_fundamentals: Dict of prior-period metrics (optional).

        Returns:
            Integer Piotroski F-score in [0, 9].
        """
        score = 0

        roa = _get(fundamentals, "roa")
        fcf_yield = _get(fundamentals, "fcf_yield")
        rev_growth = _get(fundamentals, "revenue_growth_yoy")

        # F1: ROA > 0
        if not math.isnan(roa) and roa > 0:
            score += 1

        # F2: Operating cash flow > 0 (proxy: fcf_yield > 0)
        if not math.isnan(fcf_yield) and fcf_yield > 0:
            score += 1

        # F3: Delta ROA > 0 (use prior-period if available, else proxy)
        if prev_fundamentals is not None:
            roa_prev = _get(prev_fundamentals, "roa")
            if not math.isnan(roa) and not math.isnan(roa_prev) and roa > roa_prev:
                score += 1
        elif not math.isnan(rev_growth) and rev_growth > 0:
            score += 1

        # F4: Cash flow > ROA (proxy: fcf_yield > roa)
        if not math.isnan(fcf_yield) and not math.isnan(roa) and fcf_yield > roa:
            score += 1

        # F5-F8: require prior-period comparison
        if prev_fundamentals is not None:
            # F5: Delta leverage < 0 (debt_to_equity declining)
            dte_cur = _get(fundamentals, "debt_to_equity")
            dte_prev = _get(prev_fundamentals, "debt_to_equity")
            if not math.isnan(dte_cur) and not math.isnan(dte_prev) and dte_cur < dte_prev:
                score += 1

            # F6: Delta current ratio > 0
            cr_cur = _get(fundamentals, "current_ratio")
            cr_prev = _get(prev_fundamentals, "current_ratio")
            if not math.isnan(cr_cur) and not math.isnan(cr_prev) and cr_cur > cr_prev:
                score += 1

            # F7: No new shares issued (revenue_per_share not declining
            # while revenue grows — dilution indicator)
            rps_cur = _get(fundamentals, "revenue_per_share")
            rps_prev = _get(prev_fundamentals, "revenue_per_share")
            if not math.isnan(rps_cur) and not math.isnan(rps_prev) and rps_cur >= rps_prev:
                score += 1

            # F8: Delta gross margin > 0
            gm_cur = _get(fundamentals, "gross_margin")
            gm_prev = _get(prev_fundamentals, "gross_margin")
            if not math.isnan(gm_cur) and not math.isnan(gm_prev) and gm_cur > gm_prev:
                score += 1

        # F9: Delta asset turnover > 0 (prior-period if available, else proxy)
        if prev_fundamentals is not None:
            at_cur = _get(fundamentals, "asset_turnover")
            at_prev = _get(prev_fundamentals, "asset_turnover")
            if not math.isnan(at_cur) and not math.isnan(at_prev) and at_cur > at_prev:
                score += 1
        elif not math.isnan(rev_growth) and rev_growth > 0:
            score += 1

        return score

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_sector_medians(
        ticker_fundamentals: dict[str, dict],
        sector_map: dict[str, str],
    ) -> dict[str, float]:
        """Compute per-sector median P/E ratios from the universe.

        Args:
            ticker_fundamentals: Full universe fundamentals.
            sector_map: Ticker -> GICS sector name.

        Returns:
            Dict of sector name -> median P/E, excluding NaN values and
            negative P/E ratios.
        """
        sector_pes: dict[str, list[float]] = {}
        for ticker, fundamentals in ticker_fundamentals.items():
            sector = sector_map.get(ticker)
            if not sector:
                continue
            pe = _get(fundamentals, "pe")
            if math.isnan(pe) or pe <= 0:
                continue
            sector_pes.setdefault(sector, []).append(pe)

        result: dict[str, float] = {}
        for sector, pes in sector_pes.items():
            if pes:
                result[sector] = median(pes)

        logger.debug(
            "Computed sector P/E medians for %d sectors",
            len(result),
        )
        return result
