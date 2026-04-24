"""Lazy Prices — 10-K / 10-Q change-based alpha (Cohen-Malloy-Nguyen 2018).

Companies that change the wording of their disclosures produce
abnormally negative forward returns. We approximate the paper's
metric with a text-similarity score on two sections:

- Risk Factors (Item 1A)
- Management's Discussion & Analysis (Item 7 in 10-K, Item 2 in 10-Q)

The score is ``1 - similarity`` weighted 60/40 between risk factors
and MD&A, rescaled to 0-100 where 100 = maximal divergence from the
prior filing.

We use ``difflib.SequenceMatcher`` on token streams (not characters)
so small formatting changes don't dominate the signal.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from sibyl.research.filing_parser import FilingSections, parse_10k_sections

logger = logging.getLogger(__name__)


# Weight applied to risk factors vs MD&A in the composite score.
RISK_FACTOR_WEIGHT = 0.6
MDNA_WEIGHT = 0.4


_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9'\-]*")


def tokenize(text: str) -> list[str]:
    """Lowercase tokenize on words (ignoring punctuation/whitespace)."""
    if not text:
        return []
    return [m.group(0).lower() for m in _TOKEN_RE.finditer(text)]


def token_similarity(a: str, b: str, *, max_tokens: int = 20000) -> float:
    """Token-level ``SequenceMatcher.ratio()``.

    Both inputs are truncated to ``max_tokens`` tokens to keep the
    O(n*m) comparison tractable on full 10-Ks.
    """
    ta = tokenize(a)[:max_tokens]
    tb = tokenize(b)[:max_tokens]
    if not ta and not tb:
        return 1.0
    if not ta or not tb:
        return 0.0
    matcher = SequenceMatcher(a=ta, b=tb, autojunk=False)
    return matcher.ratio()


@dataclass
class LazyPricesResult:
    """Output of a Lazy-Prices diff."""

    risk_factor_similarity: float
    mdna_similarity: float
    composite_similarity: float  # weighted blend
    risk_factor_change: float  # 1 - risk_factor_similarity
    mdna_change: float  # 1 - mdna_similarity
    score: int  # 0-100, integer for compat with anomaly_score

    @property
    def is_significant(self) -> bool:
        """Heuristic: score >= 50 flags a notable disclosure shift."""
        return self.score >= 50


def diff_filings(
    current: FilingSections | str | bytes,
    prior: FilingSections | str | bytes,
) -> LazyPricesResult:
    """Compute a Lazy-Prices score between two 10-K / 10-Q filings.

    Accepts either already-parsed :class:`FilingSections` objects or
    raw HTML/text bodies.  Missing sections are treated as perfectly
    similar (no signal) so the score isn't dominated by layout drift.
    """
    current_sections = (
        current if isinstance(current, FilingSections) else parse_10k_sections(current)
    )
    prior_sections = prior if isinstance(prior, FilingSections) else parse_10k_sections(prior)

    rf_sim = token_similarity(current_sections.risk_factors, prior_sections.risk_factors)
    md_sim = token_similarity(current_sections.mdna, prior_sections.mdna)

    # If a section is missing in BOTH, treat similarity as 1.0 (no change).
    if not current_sections.risk_factors and not prior_sections.risk_factors:
        rf_sim = 1.0
    if not current_sections.mdna and not prior_sections.mdna:
        md_sim = 1.0

    composite = RISK_FACTOR_WEIGHT * rf_sim + MDNA_WEIGHT * md_sim
    change = 1.0 - composite
    score = max(0, min(100, int(round(change * 100))))

    return LazyPricesResult(
        risk_factor_similarity=rf_sim,
        mdna_similarity=md_sim,
        composite_similarity=composite,
        risk_factor_change=1.0 - rf_sim,
        mdna_change=1.0 - md_sim,
        score=score,
    )


__all__ = [
    "LazyPricesResult",
    "MDNA_WEIGHT",
    "RISK_FACTOR_WEIGHT",
    "diff_filings",
    "token_similarity",
    "tokenize",
]
