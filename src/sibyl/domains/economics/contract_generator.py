"""
Generate paper trading contract IDs for economics macro events.

Strike-less event-level forms (KXCPI-{YY}{MON} / KXPAYROLLS-{YY}{MON} /
KXGDP-{YY}Q{N} / KXRATECUTCOUNT-{YY}DEC31) are deliberately NOT emitted
(ADR-021): they are event tickers, not real Kalshi market tickers (real ones
carry strikes, e.g. KXPAYROLLS-26NOV-T20000, KXRATECUTCOUNT-26DEC31-T3). The
parser gives them threshold=None, so the settler
(cli/factory._make_economics_settler) skips them forever — every recorded
prediction became an unsettleable ledger orphan. Threshold-strike contracts
are curated in configs/paper_economics.toml instead; this generator emits
nothing until it can source real strike ladders (e.g. Kalshi auto-discovery).

Usage:
    from sibyl.domains.economics.contract_generator import generate_paper_contracts

    contracts = generate_paper_contracts()
    # []
"""

from __future__ import annotations

from datetime import datetime


def generate_paper_contracts(as_of: datetime | None = None) -> list[str]:
    """Generate economics contract IDs for upcoming macro events.

    Returns no contracts today: every previously-generated form was a
    strike-less event ticker the settler can never resolve (see module
    docstring). Kept as the factory seam so real strike-ful generation
    (Kalshi discovery) can slot back in without re-wiring.

    Args:
        as_of: Current time (unused until strike-ful generation returns).

    Returns:
        Empty list.
    """
    del as_of  # reserved for strike-ful generation
    return []
