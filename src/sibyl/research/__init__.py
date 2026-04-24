"""Research registry + SEC EDGAR scout.

The registry/scout/digest pieces track ML research items and arXiv
sweeps. The ``edgar_client``, ``filing_parser``, ``lazy_prices``,
and ``sec_scout`` modules add a separate SEC-filing scanner that
surfaces 8-K / Form 4 / 13D / 10-K anomalies via a local 70B LLM.
"""

from sibyl.research.registry import ResearchEntry, ResearchRegistry

__all__ = [
    "EdgarClient",
    "ResearchEntry",
    "ResearchRegistry",
    "SECScout",
    "TokenBucketRateLimiter",
    "diff_filings",
    "parse_filing",
]

# Lazy imports: sibyl.research.digest and sibyl.research.scout available but not eagerly loaded


def __getattr__(name: str):  # pragma: no cover - simple lazy loader
    if name in ("EdgarClient", "TokenBucketRateLimiter"):
        from sibyl.research import edgar_client

        return getattr(edgar_client, name)
    if name == "SECScout":
        from sibyl.research.sec_scout import SECScout

        return SECScout
    if name == "diff_filings":
        from sibyl.research.lazy_prices import diff_filings

        return diff_filings
    if name == "parse_filing":
        from sibyl.research.filing_parser import parse_filing

        return parse_filing
    raise AttributeError(name)
