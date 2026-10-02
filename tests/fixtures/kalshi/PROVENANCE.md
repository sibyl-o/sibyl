# Kalshi fixtures: where each byte came from

## `venue_20261002T211721Z/`: VENUE BYTES

Captured from gmk at 2026-10-02 21:17:21Z (by tau, #2473), copied byte-identical:

| file | request | what it shows |
|---|---|---|
| `market_single.json` | `GET /markets/KXHIGHNY-26OCT03-T75` | prices only as `*_dollars` (4 dp), counts only as `*_fp`, FRACTIONAL counts (`volume_fp` "1918.24"), no integer price or count key |
| `orderbook.json` | `GET /markets/KXHIGHNY-26OCT03-T75/orderbook` | the book under `orderbook_fp` (`yes_dollars` / `no_dollars`), no `orderbook` key; levels run ASCENDING in price (the best bid is the LAST level), against the endpoint doc's "organized from best to worst" |
| `markets_open_kxhighny.json` | `GET /markets?series_ticker=KXHIGHNY&status=open` | three open markets, same field set |
| `positions.json` | `GET /portfolio/positions` | the account holds nothing (`market_positions: []`) |

`orderbook.json` and `market_single.json` were taken in the same capture: the book's
best YES bid (0.0100 x 371.38) is the market's `yes_bid_dollars` / `yes_bid_size_fp`, and
its best NO bid (0.9800 x 28.00) gives the market's `yes_ask_dollars` 0.0200 /
`yes_ask_size_fp` 28.00. The tests use that agreement as a reality-contact check.

## `spec_shaped/`: SPEC-SHAPED, NOT VENUE BYTES

The account holds nothing, so no order, fill or position could be captured.

- `ws_*.json`: verbatim `examples[0].payload` of `components.messages.{orderbookSnapshot,
  orderbookDelta, ticker, fill}` in `https://docs.kalshi.com/asyncapi.yaml` (fetched
  2026-10-02, sha256 prefix 304956d30c986b02).
- `rest_*.json`: `https://docs.kalshi.com/openapi.yaml` v3.32.0 (sha256 prefix
  fc70d406efd7a27d) has no example for `Order`, `Fill` or `MarketPosition`. Each body is
  built from that schema's REQUIRED fields, plus the deprecated `side`/`action` the venue
  still emits, with values in the documented formats (`FixedPointDollars` up to 6 dp,
  `FixedPointCount` 2 dp). Replace them with venue bytes once the account has activity.
