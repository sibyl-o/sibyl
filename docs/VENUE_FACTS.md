# Venue facts — what the venue itself says, captured

**Read this before building anything that infers what a contract settles.**

This file exists because of a measured failure. Across months, sibyl scored a different
event than Kalshi settles. The response was to build an ADR (352 lines), a capture module,
a migration, a 749-line agreement checker, and a statistical derivation of the contract
geometry from 1,219 settled rows — all machinery to *infer* a fact the venue publishes in
plain English, free and unauthenticated. The answer was one `curl`:

```
$ curl -s "https://api.elections.kalshi.com/trade-api/v2/markets?event_ticker=KXHIGHCHI-26SEP18"
"If the maximum temperature recorded at Chicago (CLIMDW) for Sep 18, 2026, is between
 76-77° fahrenheit according to The Weather Company, then the market resolves to Yes."
```

Inference feels like engineering; reading feels like it isn't. That asymmetry is the bug.
So the rule is a file read, not a habit: **before writing code that determines X about a
venue, check whether X is written down here. If it is not, fetch it and add it.**

Every entry carries the date it was captured and the command that captured it, because a
venue changes and a stale fact asserted confidently is the failure this file prevents.

---

## Kalshi

Base URL: `https://api.elections.kalshi.com/trade-api/v2`. Reading markets needs no auth.

```bash
# one market
curl -s "$BASE/markets/$TICKER"
# a whole event's ladder — do this before reasoning about geometry
curl -s "$BASE/markets?event_ticker=$EVENT&limit=100"
```

### The fields that carry settlement geometry

`strike_type`, `floor_strike`, `cap_strike` are returned **per market** and are
authoritative. `rules_primary` states the rule in English, including the data source and
station. The **ticker string is not geometry** — see below.

Our `Contract` model has carried `strike_type`/`floor_strike`/`cap_strike` since
`markets/base.py`, and `exchanges/kalshi/schemas.py:408-410` has always populated them. The
crypto path reads them (`CryptoContractParser.parse_from_market`); weather did not, which
is why weather ledger rows have those columns NULL while crypto's are filled.

### Weather (`KXHIGH*`) — captured 2026-09-18

Verified identical across `KXHIGHCHI`, `KXHIGHDEN`, `KXHIGHLAX`, `KXHIGHMIA`, `KXHIGHNY`.

```
KXHIGHCHI-26SEP18-T70     less     cap=70     "is less than 70 degrees"
KXHIGHCHI-26SEP18-B70.5   between  [70, 71]   "is between 70-71 degrees"
KXHIGHCHI-26SEP18-B72.5   between  [72, 73]
KXHIGHCHI-26SEP18-B74.5   between  [74, 75]
KXHIGHCHI-26SEP18-B76.5   between  [76, 77]
KXHIGHCHI-26SEP18-T77     greater  floor=77   "is greater than 77 degrees"
```

**THE LETTER CARRIES NO DIRECTION.** `T` is the `less` tail at the BOTTOM of a ladder and
the `greater` tail at the TOP. `B{x}.5` is the **interval `[x, x+1]`**, not "below x".

**An event is a PARTITION, not a threshold ladder.** The intervals step by two and are
disjoint, so over integer temperatures the cells are exhaustive and mutually exclusive —
`{<=69} {70,71} {72,73} {74,75} {76,77} {>=78}` — and exactly one settles YES. This is the
same object as a crypto scalar bracket. Anything that treats a weather leg as an
independent exceedance is modelling the wrong thing.

**Settlement source is The Weather Company at a NAMED station**, not NWS and not a city
centroid: `CLIMDW` (Chicago **Midway**), `CLIDEN`, `CLILAX`, `CLIMIA`. The settlement
response carries the verdict and the ticker; it does **not** carry the reading behind it.

Measured consequence of reading the letter instead of these fields: agreement with the
venue's own determinations was **48.0%** over 1,219 settled contracts. Reading the geometry
above: **85.3%**, and **99.3%** once the observation is more than 2°F from a flip point.
The residual is the NWS-vs-TWC source gap and is boundary-localized.

### Crypto (`KXBTC`, `KXETH`) — captured 2026-09-18

```
KXBTC-26SEP1717-T85249.99   greater  floor=85249.99
KXBTC-26SEP1717-T65750      less     cap=65750
```

Same lesson: one `T` prefix, both directions. Same partition shape (one `less` bottom tail,
`between` brackets, one `greater` top tail).

**Settles on the simple average of the sixty seconds of CF Benchmarks' Bitcoin Real-Time
Index (BRTI) before 5 PM EDT** — not a spot price, and not CoinMarketCap.
`domains/crypto/settlement_rules.py` carries `_DEFAULT_ORACLE = "CoinMarketCap"`, which is
wrong on both the source and the statistic. Tracked in #2282.

### Market lifetime (corrected 2026-09-30)

Kalshi's **LIVE** endpoints drop settled markets after roughly 2-3 months: the archive's own
cutoff (`GET /historical/cutoff`) read `market_settled_ts` 2026-07-31 on 2026-09-30, and a
market settled before it answers 404 live. For example, `KXHIGHCHI-26JUL15-T96` answered
404, and `GET /markets?event_ticker=KXHIGHCHI-26JUL15` returned 0 markets, while a
September event still listed its 6.

The venue's **ARCHIVE**, `/trade-api/v2/historical/markets` (public: fetched with no
credentials; cursor-paginated), keeps them. Verified 2026-09-30:
- `KXHIGHCHI-26JUL15-T96` there is `finalized`, `result` `yes`, `expiration_value` `95.00`,
  with all 6 markets of its event.
- A 2025 NFL prop (`KXNFLPASSYDS-25DEC14LACKC-LACJHERBERT10-175`) is 404 live and
  `finalized` with its result in the archive.
- The five weather series' whole archive holds 18,720 KX-era markets in 3,120 events,
  closing 2024-10-25 → 2026-07-30. Every one is `finalized` with a result and a
  settlement time; 14,418 carry a non-empty `expiration_value`.

The requests, times and body hashes are in `docs/adr/evidence/2026-09-30-kalshi-archive.md`.

- **So a 404 on the live endpoint is not evidence that a determination is lost: ask the
  archive.** The determination capture does (`sibyl.reality.kalshi_determination`: on a
  live 404, and only then, it asks `/historical/markets/{ticker}`).
- **What the archive does NOT restore:** quote or order-book history. It holds each
  market's final state.
- The earlier text here ("unrecoverable — the observer is the only archive") was wrong for
  determinations; ADR-026 Erratum 2026-09-30 records the correction.
- "We hold no capture" is still never evidence that a market is gone.

---

## Adding an entry

1. Fetch it. Put the exact command in the entry.
2. Quote the venue verbatim — its words, not a paraphrase.
3. Date it.
4. If it contradicts something in our code, say where, with a file:line.
