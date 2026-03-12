"""
Generate paper trading contract IDs for economics macro events.

In paper mode, generates Kalshi-format contract IDs for upcoming
FOMC rate decisions, CPI releases, GDP prints, and payrolls reports.

Usage:
    from sibyl.domains.economics.contract_generator import generate_paper_contracts

    contracts = generate_paper_contracts()
    # ['KXRATECUTCOUNT-26DEC31', 'KXCPI-26MAR', 'KXGDP-26Q1', ...]
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

_MONTH_ABBR = [
    "",
    "JAN",
    "FEB",
    "MAR",
    "APR",
    "MAY",
    "JUN",
    "JUL",
    "AUG",
    "SEP",
    "OCT",
    "NOV",
    "DEC",
]


def generate_paper_contracts(
    as_of: datetime | None = None,
    horizon_days: int = 90,
) -> list[str]:
    """Generate economics contract IDs for upcoming macro events.

    Creates contracts for:
      - Rate cuts (year-end count): KXRATECUTCOUNT-YYDEC31
      - CPI (monthly): KXCPI-YYMMM
      - GDP (quarterly): KXGDP-YYQN
      - Payrolls (monthly): KXPAYROLLS-YYMMM

    Args:
        as_of: Current time (defaults to now UTC).
        horizon_days: How far ahead to generate contracts. Default 90 days.

    Returns:
        List of contract ID strings.
    """
    if as_of is None:
        as_of = datetime.now(UTC)

    yy = as_of.year % 100
    end = as_of + timedelta(days=horizon_days)
    contracts: list[str] = []

    # Rate cut count — always generate year-end contract
    contracts.append(f"KXRATECUTCOUNT-{yy}DEC31")

    # Monthly indicators: CPI and Payrolls
    dt = as_of.replace(day=1)
    while dt <= end:
        month_abbr = _MONTH_ABBR[dt.month]
        yr = dt.year % 100
        contracts.append(f"KXCPI-{yr}{month_abbr}")
        contracts.append(f"KXPAYROLLS-{yr}{month_abbr}")
        # Advance to next month
        if dt.month == 12:
            dt = dt.replace(year=dt.year + 1, month=1)
        else:
            dt = dt.replace(month=dt.month + 1)

    # GDP — quarterly
    for q in range(1, 5):
        q_start_month = (q - 1) * 3 + 1
        q_start = as_of.replace(month=q_start_month, day=1)
        q_end = q_start.replace(
            month=q_start_month + 2,
            day=28,
        )
        # Include if quarter end is within horizon
        if q_end >= as_of and q_start <= end:
            contracts.append(f"KXGDP-{yy}Q{q}")

    return contracts
