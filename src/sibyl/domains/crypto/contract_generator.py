"""
Generate paper trading contract IDs from current spot prices.

In paper mode, there's no live KalshiClient to discover real markets.
Instead, we generate synthetic contract IDs that the CryptoContractParser
can parse, with strikes bracketing the current spot price and expiries
spread across multiple horizons.

Usage:
    from sibyl.domains.crypto.contract_generator import generate_paper_contracts

    contracts = generate_paper_contracts({"BTC": 97000.0, "ETH": 2600.0})
    # ['KXBTC-26FEB1917-T99000', 'KXBTC-26FEB1917-B95000', ...]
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

# Strike offsets as fractions of spot price
_STRIKE_OFFSETS = [0.02, 0.05]


def generate_paper_contracts(
    spot_prices: dict[str, float],
    expiry_days: list[int] | None = None,
    strikes_per_asset: int = 4,
) -> list[str]:
    """Generate paper contract IDs bracketing current spot prices.

    For each asset and expiry horizon, generates both T (above) and B (below)
    contracts at offsets around spot. The ticker format matches Kalshi's
    alpha-date format so CryptoContractParser can parse them.

    Args:
        spot_prices: Mapping of asset symbol to current price (e.g. {"BTC": 97000.0}).
        expiry_days: List of days-from-now for contract expiries. Defaults to [3, 7, 14].
        strikes_per_asset: Max number of strikes per asset per expiry (even number
            recommended — half above, half below). Defaults to 4.

    Returns:
        Deduplicated list of contract ID strings.
    """
    if expiry_days is None:
        expiry_days = [3, 7, 14]

    now = datetime.now(UTC)
    contracts: list[str] = []
    seen: set[str] = set()

    half = max(1, strikes_per_asset // 2)
    offsets = _STRIKE_OFFSETS[:half]

    for asset, spot in spot_prices.items():
        asset_upper = asset.upper()
        for days in expiry_days:
            expiry = now + timedelta(days=days)
            date_part = _format_date(expiry)

            for offset in offsets:
                # Above strike (T direction)
                above = _round_strike(spot * (1 + offset), asset_upper)
                ticker_t = f"KX{asset_upper}-{date_part}-T{above}"
                if ticker_t not in seen:
                    contracts.append(ticker_t)
                    seen.add(ticker_t)

                # Below strike (B direction)
                below = _round_strike(spot * (1 - offset), asset_upper)
                ticker_b = f"KX{asset_upper}-{date_part}-B{below}"
                if ticker_b not in seen:
                    contracts.append(ticker_b)
                    seen.add(ticker_b)

    return contracts


def _format_date(dt: datetime) -> str:
    """Format datetime as Kalshi alpha-date: YYMONDDhh (e.g. 26FEB1917).

    Hour is always 17 (5PM ET) to match Kalshi's standard expiry time.
    """
    yy = dt.year % 100
    mon = _MONTH_ABBR[dt.month]
    return f"{yy:02d}{mon}{dt.day:02d}17"


def _round_strike(value: float, asset: str) -> int:
    """Round strike to a clean integer appropriate for the asset.

    BTC: round to nearest 500 (e.g., 97500, 98000)
    ETH: round to nearest 10 (e.g., 2650, 2700)
    """
    if asset == "BTC":
        return int(round(value / 500) * 500)
    if asset == "ETH":
        return int(round(value / 10) * 10)
    # Fallback: round to nearest integer
    return int(round(value))
