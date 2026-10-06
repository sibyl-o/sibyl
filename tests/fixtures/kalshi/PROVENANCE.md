# Kalshi fixtures: where each byte came from

## `venue_20261002T211721Z/`: VENUE BYTES

Captured from gmk at 2026-10-02 21:17:21Z (by tau, #2473), copied byte-identical:

| file | request | what it shows |
|---|---|---|
| `market_single.json` | `GET /markets/KXHIGHNY-26OCT03-T75` | prices only as `*_dollars` (4 dp), counts only as `*_fp`, FRACTIONAL counts (`volume_fp` "1918.24"), no integer price or count key |
| `orderbook.json` | `GET /markets/KXHIGHNY-26OCT03-T75/orderbook` | the book under `orderbook_fp` (`yes_dollars` / `no_dollars`), no `orderbook` key; levels run ASCENDING in price (the best bid is the LAST level), against the endpoint doc's "organized from best to worst" |
| `markets_open_kxhighny.json` | `GET /markets?series_ticker=KXHIGHNY&status=open` | three open markets, same field set |
| `positions.json` | `GET /portfolio/positions` | the account holds nothing (`market_positions: []`) |

sha256 of each file as delivered from gmk (`.claude/handoff/2026-10-02/kalshi_2473/venue_bytes_20261002T211721Z/`, byte-identical by `cmp`). `test_fixed_point.py::test_the_venue_fixtures_are_the_captured_bytes` re-derives them:

| file | sha256 |
|---|---|
| `market_single.json` | `6dcfaf1459539e2f6bad3603474728f49df08e040ee352962cafcdb713250ad0` |
| `markets_open_kxhighny.json` | `352a7466c7397fc50e4c72128da114d836dcc2ed187f6032cf03c080f7659f53` |
| `orderbook.json` | `35e25515f1b40ecd3f0c9d20cf4575307e59959f657d1e62d18261a55100c0d8` |
| `positions.json` | `f41f53e3ea054c08cf55db57549181963aea0d13dd19e3f431f24c28eb01c8e4` |

`orderbook.json` and `market_single.json` were taken in the same capture: the book's
best YES bid (0.0100 x 371.38) is the market's `yes_bid_dollars` / `yes_bid_size_fp`, and
its best NO bid (0.9800 x 28.00) gives the market's `yes_ask_dollars` 0.0200 /
`yes_ask_size_fp` 28.00. The tests use that agreement as a reality-contact check.

## `spec_shaped/`: SPEC-SHAPED, NOT VENUE BYTES

The account holds nothing, so no order, fill or position could be captured.

- `ws_*.json`: verbatim `examples[0].payload` of `components.messages.{orderbookSnapshot,
  orderbookDelta, ticker, fill}` in `https://docs.kalshi.com/asyncapi.yaml` (fetched
  2026-10-02, sha256 prefix 304956d30c986b02).
- `ws_orderbook_snapshot_yes_leg.json`: DERIVED, not verbatim. It is the asyncapi snapshot example above with its NO side re-expressed in YES-leg pricing (each NO price p written as 1 − p), as the venue reports it under `use_yes_price=true` ("no-side ... updates are reported in yes-leg pricing", asyncapi.yaml `use_yes_price`). sibyl subscribes with `use_yes_price=true` (#2473 K1). The example itself was written under the default, `false`.
- `rest_*.json`: `https://docs.kalshi.com/openapi.yaml` v3.32.0 (sha256 prefix
  fc70d406efd7a27d) has no example for `Order`, `Fill` or `MarketPosition`. Each body is
  built from that schema's REQUIRED fields, plus the deprecated `side`/`action` the venue
  still emits, with values in the documented formats (`FixedPointDollars` up to 6 dp,
  `FixedPointCount` 2 dp). Replace them with venue bytes once the account has activity.
