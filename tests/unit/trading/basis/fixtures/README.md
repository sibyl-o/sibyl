# Fixtures for Coinbase Funding Series Tests

## coinbase_products.json

Canned Coinbase products endpoint response (4 entries) captured 2026-07-04.

| Product ID | Type | Captured/Synthetic | Notes |
|---|---|---|---|
| `BIP-20DEC30-CDE` | Perp-style CDE | Captured live 2026-07-04 | nano BTC perpetual CDE; has funding_rate="0.000011", funding_time, open_interest |
| `EIP-20DEC30-CDE` | Perp-style CDE | **SYNTHETIC** | constructed from the BIP structure — no live EIP-*-CDE products existed at capture time; empty price deliberately tests the price=None path |
| `BIT-31JUL26-CDE` | Dated future | Captured live 2026-07-04 | BTC dated future with -CDE suffix; filtered OUT (prefix is BIT, not BIP/EIP) |
| `BIT-25SEP26` | Dated future | **SYNTHETIC** | no -CDE suffix; tests the suffix exclusion filter |

The first two (BIP/EIP -CDE) are the canonical production-scan targets. The latter two test filter edge cases: one has a non-matching prefix (BIT), and one lacks the -CDE suffix. When Coinbase lists real EIP-*-CDE products, re-capture and replace the synthetic entry.

## brr_page_next_data.json

Trimmed `__NEXT_DATA__` payload from the CF Benchmarks page for BRR (the CME CF
Bitcoin Reference Rate), captured live 2026-07-03. Deliberately retains the
stale head values (~108k, July 2025) alongside the current tail — the stale
entries are the real-world regression case for `validate_brr`'s sanity gate.

## ethusd_rti_page_next_data.json

Trimmed `__NEXT_DATA__` payload from the CF Benchmarks page for ETHUSD_RTI
(the CME CF Ether-Dollar Real Time Index), captured live 2026-08-10. RTI-type
pages carry **no `indexConfig.rrs` key at all** — the series lives at
`props.pageProps.indexConfig.rtis` with `{value, time}` entries (no `star`).
This is the regression fixture for the 2026-08-06 basis-harvest breakage: the
orchestrator's MET leg fetches this page and the parser raised
`indexConfig.rrs not found` on every hourly cycle until `parse_brr_next_data`
learned the `rtis` fallback. Trimmed to 3 of 3600 entries (head + last 2).
