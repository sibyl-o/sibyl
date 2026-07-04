# Fixtures for Coinbase Funding Series Tests

## coinbase_products.json

Canned Coinbase products endpoint response (4 entries) captured 2026-07-04.

| Product ID | Type | Captured/Synthetic | Notes |
|---|---|---|---|
| `BIP-20DEC30-CDE` | Live | Captured 2026-07-04 | nano BTC perpetual CDE; has funding_rate="0.000011", funding_time, open_interest |
| `EIP-20DEC30-CDE` | Live | Captured 2026-07-04 | nano ETH perpetual CDE; empty price (tests price=None case); same structure as BIP |
| `BIT-31JUL26-CDE` | Expiring | Captured 2026-07-04 | BTC futures (expires 2026-07-31) with -CDE suffix; filtered OUT (prefix is BIT, not BIP/EIP) |
| `BIT-25SEP26` | Expiring | Synthetic | BTC futures (expires 2026-09-25); **no -CDE suffix**; tests exclusion filter |

The first two (BIP/EIP -CDE) are the canonical production-scan targets. The latter two test filter edge cases: one has a non-matching product type (BIT not BIP/EIP), and one lacks the -CDE suffix.

## brr_page_next_data.json

Trimmed fixture from cfbenchmarks Basis Rate Report page (2026-07-03 capture).
Used for BRR polling tests; contains stale-head values for verification.
