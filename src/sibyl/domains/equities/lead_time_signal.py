"""Long-horizon lead-time signal extraction (Phase 2B of consolidation plan).

The operator's $MU thesis: companies with multi-quarter supply commitments
(HBM3e parts at 52-week lead time) have *revenue locked in* months before
the market prices the binding. A long-horizon equity head can score this
class of bet — but only if the feature reaches the model in the first place.

This module is the bridge between three data sources Sibyl already pulls
and a single, model-consumable feature:

  1. ``SupplyChainAnalyzer`` (already in extractor) — peer concentration
     proxies. Stays as-is; we just stop dropping its output on the floor.
  2. LLM analyst (``analysis_prompts``) — a new ``lead_time_weeks`` field
     in the filing prompt asks Claude to read the CapEx note + risk
     factors and estimate the longest binding lead-time on inputs.
  3. SEC filing parser (``research.filing_parser``) — deterministic
     regex over 10-K/10-Q Item 1A "Risk Factors" and Item 7 MD&A for
     "lead time of N weeks/months/years" phrases. Free, deterministic,
     unaffected by LLM rate limits or cost.

The three sources combine with a precedence: LLM (most reliable when
present) > SEC text (deterministic, often present) > supply-chain proxy
(weakest signal but always available). All three combined yields a
single ``llm_lead_time_weeks`` feature in [0, 104] (2-year cap).

Pure functions. Stateless. Caller wires the inputs.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


# Cap at 2 years — anything longer is almost certainly a parse error
# (e.g. "long-term debt has 10-year maturity" mis-read as a part lead time).
LEAD_TIME_WEEKS_CAP = 104.0

# Conversion factors to weeks.
_MONTH_TO_WEEKS = 4.345  # 52.142/12
_YEAR_TO_WEEKS = 52.0
_DAY_TO_WEEKS = 1.0 / 7.0
_QUARTER_TO_WEEKS = 13.0

# Pattern: "lead time of N (weeks|months|years|days|quarters)"
# Covers "12-month lead time", "lead time of 6 months", "52-week lead time"
# Tolerates "to" ranges by taking the high end ("12 to 18 months" → 18).
_LEAD_TIME_PATTERN = re.compile(
    r"""
    (?:lead[\s-]?time(?:s)?\s+(?:of\s+)?|             # "lead time of " / "lead times "
     ([\d.]+)(?:\s*(?:to|[-–])\s*([\d.]+))?           # "12" or "12-18" or "12 to 18"
     [-\s]*(week|month|year|day|quarter)s?\s+
     (?:lead[\s-]?time|binding|commitment|supply|order|delivery))
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Looser fallback: "N (weeks|months|years) lead time"
_LEAD_TIME_PATTERN_SUFFIX = re.compile(
    r"([\d.]+)\s*(?:to|[-–])?\s*([\d.]+)?\s*(week|month|year|day|quarter)s?\s+lead[\s-]?time",
    re.IGNORECASE,
)

# Prefix pattern: "lead time of N (weeks|months|years)"
_LEAD_TIME_PATTERN_PREFIX = re.compile(
    r"lead[\s-]?time(?:s)?\s+(?:of\s+|is\s+|are\s+)?([\d.]+)\s*(?:to|[-–])?\s*([\d.]+)?\s*(week|month|year|day|quarter)s?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class LeadTimeFeatures:
    """Output of :func:`extract_lead_time_features`. All weeks, NaN unknown."""

    llm_lead_time_weeks: float
    """Longest binding lead-time in weeks, capped at 104 (2 years).
    NaN when no source produced a value."""

    llm_lead_time_x_capex_ratio: float
    """Lead-time-weeks × (capex / revenue). Captures: a 52-week binding is
    weighty for a high-capex business and barely matters for a low-capex one.
    NaN when capex or revenue is missing."""

    source: str
    """Which input produced the value: ``llm``, ``sec_text``, ``proxy``, or
    ``none``. Useful for debugging feature drift."""


def _to_weeks(value: float, unit: str) -> float:
    """Convert a numeric duration in the given unit to weeks."""
    unit = unit.lower()
    if unit.startswith("week"):
        return value
    if unit.startswith("month"):
        return value * _MONTH_TO_WEEKS
    if unit.startswith("year"):
        return value * _YEAR_TO_WEEKS
    if unit.startswith("day"):
        return value * _DAY_TO_WEEKS
    if unit.startswith("quarter"):
        return value * _QUARTER_TO_WEEKS
    return float("nan")


def parse_lead_time_from_text(text: str) -> float:
    """Return the longest binding lead-time in weeks found in ``text``.

    Scans for both prefix ("lead time of 12 months") and suffix ("12-month
    lead time") variants. When a range is given (12-18 months), the high
    end is taken (conservative for the operator — longer lead time = more
    revenue locked in). Returns NaN when no match.
    """
    if not text:
        return float("nan")

    best_weeks = float("nan")
    for pattern in (_LEAD_TIME_PATTERN_PREFIX, _LEAD_TIME_PATTERN_SUFFIX):
        for match in pattern.finditer(text):
            try:
                low = float(match.group(1))
                high_raw = match.group(2)
                high = float(high_raw) if high_raw else low
                value = max(low, high)
                unit = match.group(3)
            except (ValueError, IndexError):
                continue
            weeks = _to_weeks(value, unit)
            if not (weeks == weeks):  # NaN check
                continue
            weeks = min(weeks, LEAD_TIME_WEEKS_CAP)
            if not (best_weeks == best_weeks) or weeks > best_weeks:
                best_weeks = weeks
    return best_weeks


def extract_lead_time_features(
    *,
    llm_analysis: dict[str, Any] | Any | None = None,
    filing_text: str | None = None,
    supply_chain: dict[str, float] | None = None,
    capex: float | None = None,
    revenue: float | None = None,
) -> LeadTimeFeatures:
    """Combine the three sources into a single feature pair.

    Precedence (most reliable first):
      1. LLM ``lead_time_weeks`` field if present and in (0, CAP].
      2. SEC filing-text regex match if found.
      3. Supply-chain ``supplier_dependency_score`` × 52 as a weak proxy
         (high dependency → assume long lead time). Capped at CAP.

    The ratio is computed against the best-available lead-time number;
    NaN when neither capex nor revenue available, or revenue is zero.

    All inputs optional — pass what you have.
    """
    chosen_weeks = float("nan")
    source = "none"

    # 1. LLM (highest priority)
    if llm_analysis is not None:
        lt = _get_llm_field(llm_analysis, "lead_time_weeks")
        if lt is not None:
            try:
                lt_f = float(lt)
            except (TypeError, ValueError):
                lt_f = float("nan")
            if 0.0 < lt_f <= LEAD_TIME_WEEKS_CAP:
                chosen_weeks = lt_f
                source = "llm"

    # 2. SEC filing text (deterministic fallback)
    if source == "none" and filing_text:
        parsed = parse_lead_time_from_text(filing_text)
        if parsed == parsed and parsed > 0:  # not NaN, positive
            chosen_weeks = parsed
            source = "sec_text"

    # 3. Supply-chain proxy (weak, always-available fallback)
    if source == "none" and supply_chain is not None:
        dep = supply_chain.get("supplier_dependency_score")
        if dep is not None and dep == dep:  # not NaN
            try:
                dep_f = float(dep)
            except (TypeError, ValueError):
                dep_f = float("nan")
            if 0.0 < dep_f <= 1.0:
                chosen_weeks = min(dep_f * _YEAR_TO_WEEKS, LEAD_TIME_WEEKS_CAP)
                source = "proxy"

    # Compose the capex-ratio feature
    if chosen_weeks == chosen_weeks and capex is not None and revenue is not None and revenue > 0:
        try:
            ratio = chosen_weeks * (float(capex) / float(revenue))
        except (TypeError, ValueError, ZeroDivisionError):
            ratio = float("nan")
    else:
        ratio = float("nan")

    return LeadTimeFeatures(
        llm_lead_time_weeks=chosen_weeks,
        llm_lead_time_x_capex_ratio=ratio,
        source=source,
    )


def _get_llm_field(llm_analysis: dict[str, Any] | Any, key: str) -> Any:
    """Pull a field from either a dict or a dataclass-like object."""
    if isinstance(llm_analysis, dict):
        return llm_analysis.get(key)
    return getattr(llm_analysis, key, None)
