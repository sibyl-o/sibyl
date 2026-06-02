"""Cross-exchange contract matching for crypto binary contracts.

Normalizes Kalshi and Polymarket contracts into a canonical form so they
can be matched across exchanges for price comparison and arbitrage detection.

Kalshi direction encoding: T = above, B = below
Polymarket direction: YES token = above (only direction offered)

For Kalshi "below" contracts, we match against Polymarket "above" with
inverted pricing: poly_no_price = 100 - poly_yes_price.

Usage:
    matcher = ContractMatcher()
    matched = matcher.match(kalshi_markets, poly_markets)
    for m in matched:
        print(f"{m.canonical.match_key}: diff={m.price_diff_cents}¢")
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sibyl.domains.base import ContractMetadata
    from sibyl.domains.crypto.polymarket_scanner import PolymarketCryptoScanResult


@dataclass(frozen=True)
class CanonicalContract:
    """Exchange-agnostic contract identity.

    Attributes:
        asset: Underlying asset (BTC, ETH).
        strike: Strike price in whole dollars.
        expiry_date: Expiry in YYYY-MM-DD format.
        direction: "above" or "below".
    """

    asset: str
    strike: int
    expiry_date: str
    direction: str

    @property
    def match_key(self) -> str:
        """Unique key for cross-exchange matching."""
        return f"{self.asset}:{self.strike}:{self.expiry_date}:{self.direction}"


@dataclass
class MatchedContract:
    """A contract matched across two exchanges.

    Attributes:
        canonical: The canonical contract identity.
        kalshi_ticker: Kalshi contract ticker.
        kalshi_yes_cents: Kalshi YES price in cents.
        polymarket_token_id: Polymarket YES token ID.
        polymarket_yes_cents: Polymarket YES price in cents.
        price_diff_cents: Kalshi YES - Polymarket YES (positive = Kalshi more expensive).
        inverted: True if Polymarket NO was used (Kalshi below ↔ Poly above-NO).
        kalshi_settlement_source: Settlement data source for Kalshi side.
        polymarket_settlement_source: Settlement data source for Polymarket side.
    """

    canonical: CanonicalContract
    kalshi_ticker: str
    kalshi_yes_cents: int
    polymarket_token_id: str
    polymarket_yes_cents: int
    price_diff_cents: int
    inverted: bool = False
    kalshi_settlement_source: str = ""
    polymarket_settlement_source: str = ""

    @property
    def settlement_sources_differ(self) -> bool:
        """True if both sides have known but different settlement sources."""
        return (
            bool(self.kalshi_settlement_source)
            and bool(self.polymarket_settlement_source)
            and self.kalshi_settlement_source != self.polymarket_settlement_source
        )


def kalshi_to_canonical(metadata: ContractMetadata) -> CanonicalContract | None:
    """Convert parsed Kalshi metadata to a canonical contract.

    Args:
        metadata: Parsed ContractMetadata from CryptoContractParser.

    Returns:
        CanonicalContract or None if metadata lacks required fields.
    """
    extra = metadata.extra
    asset = extra.get("asset")
    strike = extra.get("strike")
    direction = extra.get("direction")
    year = extra.get("expiry_year")
    month = extra.get("expiry_month")
    day = extra.get("expiry_day")

    # Scalar-bracket 'between' contracts are NOT 2-sided (above/below) and have
    # no single canonical strike — the 2-state ContractMatcher cannot represent
    # them. Drop them here so a bracket never produces a misleading single-strike
    # canonical (cross-exchange arb for brackets is deferred to Phase B).
    if extra.get("strike_type") == "between" or direction == "between":
        return None

    if not asset or strike is None or not direction or not year or not month or not day:
        return None

    expiry_date = f"{year}-{int(month):02d}-{int(day):02d}"
    return CanonicalContract(
        asset=str(asset),
        strike=int(strike),
        expiry_date=expiry_date,
        direction=str(direction),
    )


def polymarket_to_canonical(
    scan_result: PolymarketCryptoScanResult,
) -> CanonicalContract | None:
    """Convert a Polymarket scan result to a canonical contract.

    Polymarket crypto contracts are always "above" direction (YES = above).

    Args:
        scan_result: A discovered Polymarket crypto market.

    Returns:
        CanonicalContract or None if result lacks required fields.
    """
    if not scan_result.asset or not scan_result.expiry_date:
        return None

    return CanonicalContract(
        asset=scan_result.asset,
        strike=int(scan_result.strike),
        expiry_date=scan_result.expiry_date,
        direction="above",
    )


class ContractMatcher:
    """Match crypto contracts across Kalshi and Polymarket.

    Builds a lookup from Polymarket canonical keys → scan results,
    then for each Kalshi market: compute canonical, look up match.

    For Kalshi "below" contracts, matches against the complementary
    Polymarket "above" contract with inverted=True and
    poly_price = 100 - poly_yes_price.
    """

    def match(
        self,
        kalshi_markets: list[tuple[str, ContractMetadata, int]],
        poly_markets: list[PolymarketCryptoScanResult],
    ) -> list[MatchedContract]:
        """Match Kalshi and Polymarket markets.

        Args:
            kalshi_markets: List of (ticker, metadata, yes_price_cents) tuples.
            poly_markets: List of PolymarketCryptoScanResult.

        Returns:
            List of matched contracts with price comparisons.
        """
        # Build Polymarket lookup: canonical key → scan result
        poly_lookup: dict[str, PolymarketCryptoScanResult] = {}
        for poly in poly_markets:
            canonical = polymarket_to_canonical(poly)
            if canonical is not None:
                poly_lookup[canonical.match_key] = poly

        matched: list[MatchedContract] = []

        for ticker, metadata, kalshi_yes_cents in kalshi_markets:
            canonical = kalshi_to_canonical(metadata)
            if canonical is None:
                continue

            if canonical.direction == "above":
                # Direct match: Kalshi above ↔ Polymarket above
                poly_match = poly_lookup.get(canonical.match_key)
                if poly_match is not None:
                    poly_yes = poly_match.yes_price_cents
                    matched.append(
                        MatchedContract(
                            canonical=canonical,
                            kalshi_ticker=ticker,
                            kalshi_yes_cents=kalshi_yes_cents,
                            polymarket_token_id=poly_match.token_id_yes,
                            polymarket_yes_cents=poly_yes,
                            price_diff_cents=kalshi_yes_cents - poly_yes,
                            inverted=False,
                        )
                    )
            else:
                # Inverted match: Kalshi below ↔ Polymarket above-NO
                # Kalshi below = "price will be below strike"
                # Polymarket NO on above = "price will NOT be above strike" = below
                above_canonical = CanonicalContract(
                    asset=canonical.asset,
                    strike=canonical.strike,
                    expiry_date=canonical.expiry_date,
                    direction="above",
                )
                poly_match = poly_lookup.get(above_canonical.match_key)
                if poly_match is not None:
                    # NO price on Polymarket = 100 - YES price
                    poly_no = 100 - poly_match.yes_price_cents
                    matched.append(
                        MatchedContract(
                            canonical=canonical,
                            kalshi_ticker=ticker,
                            kalshi_yes_cents=kalshi_yes_cents,
                            polymarket_token_id=poly_match.token_id_no,
                            polymarket_yes_cents=poly_no,
                            price_diff_cents=kalshi_yes_cents - poly_no,
                            inverted=True,
                        )
                    )

        return matched
