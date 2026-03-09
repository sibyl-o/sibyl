Scan prediction markets for trading opportunities.

Usage: /scan <domain> [flags]

Run the market scanner:
```bash
uv run sibyl markets scan $ARGUMENTS
```

Available domains: nfl, crypto, economics, mlb, nhl, weather, equities

This will:
1. Fetch current contracts from the exchange
2. Run domain model predictions
3. Filter for edge opportunities (model price vs market price)
4. Display ranked opportunities with confidence levels

Review the output and highlight:
- Top 3 opportunities by expected edge
- Any risk flags (low liquidity, near expiry, drift warnings)
- Contract IDs for manual review
