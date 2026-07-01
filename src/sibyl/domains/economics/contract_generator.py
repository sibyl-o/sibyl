"""
Generate paper trading contract IDs for economics macro events.

In paper mode, generates Kalshi-format contract IDs for the year-end Fed
rate-cut-count market.

Strike-less KXCPI-{YY}{MON} / KXPAYROLLS-{YY}{MON} / KXGDP-{YY}Q{N} forms are
deliberately NOT emitted (ADR-021): they are event-level fictions, not real
Kalshi market tickers (real ones carry strikes, e.g. KXPAYROLLS-26NOV-T20000).
The parser gives them threshold=None, so the settler
(cli/factory._make_economics_settler) skips them forever — every recorded
prediction became an unsettleable ledger orphan. Threshold-strike contracts
are curated in configs/paper_economics.toml instead.

Usage:
    from sibyl.domains.economics.contract_generator import generate_paper_contracts

    contracts = generate_paper_contracts()
    # ['KXRATECUTCOUNT-26DEC31']
"""

from __future__ import annotations

from datetime import UTC, datetime


def generate_paper_contracts(as_of: datetime | None = None) -> list[str]:
    """Generate economics contract IDs for upcoming macro events.

    Creates the year-end rate-cut-count contract only:
      - Rate cuts (year-end count): KXRATECUTCOUNT-YYDEC31

    Args:
        as_of: Current time (defaults to now UTC).

    Returns:
        List of contract ID strings.
    """
    if as_of is None:
        as_of = datetime.now(UTC)

    yy = as_of.year % 100
    return [f"KXRATECUTCOUNT-{yy}DEC31"]
