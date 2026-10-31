# Weather: the venue's verdict vs the NWS CLI high, X of N (2026-10-30)

Reality contact for the weather series (ADR-031): does the venue settle each KXHIGH event on
the rung that the NWS CLI daily high, read through that rung's own rules text, implies?
Follows 0c's settlement-source audit of 2026-10-29 (core 5 only: NWS-worded events
07-12..08-13 150 of 150, TWC-worded 08-14..10-28 379 of 380, the one miss KXHIGHMIA 08-29).
This note extends it to the weather-20 series and re-runs the core 5 with the same script.

## Method

Script: `scripts/hunt/wx_venue_cli_xofn.py` (committed with this note). It is read-only and
runs on gmk, piped, against gmk's checkout (HEAD `5578b4afc`, read 2026-10-30) and data:

    ssh gmk-ts 'cd /home/sibyl/sibyl && .venv/bin/python - --since 2026-07-01' \
        < scripts/hunt/wx_venue_cli_xofn.py > xofn.json

- **Verdict sources.** Both are read under `PGOPTIONS=-c default_transaction_read_only=on`
  inside `BEGIN READ ONLY … ROLLBACK`. The exact SQL is `sql()` in the script.
  - **core 5** (CHI, DEN, LAX, MIA, NY): `venue_determination`, domain weather.
  - **weather-20**: `weather_research_determination`. This is the research clone that
    migration 076 / #2676 created and that `scripts/weather_v4_capture_determinations.py`
    writes for all 20 `stations.py` series. Its rows on gmk cover event days 2026-10-07..10-28,
    first fetched 2026-10-23. The 15 series outside `venue_determination` are verdicted only
    here.
- **Which row.** For each ticker, the latest **usable** row wins (`fetch_error IS NULL` and
  `attachment = 'confirmed'`, then `fetched_at DESC`).
- **Event classes.** An event is (series, day) from the ticker.
  - `no_verdict`: some leg has no usable row.
  - `not_settled`: some leg is not `finalized`/`determined` with result `yes`/`no`.
  - Every other event with day ≥ 2026-07-01 is **in scope**.
- **Rung geometry** comes from each leg's own `rules_primary`, read by the existing R4 parser
  `sibyl.doctor.probes.venue_rules.rules_identity`. No new parser was written.
  - `between a-b` is YES iff a ≤ h ≤ b.
  - `less than c` is YES iff h < c.
  - `greater than f` is YES iff h > f.
  - An event is `rules_unreadable` if any leg's text is rejected by that parser, or names a
    metric other than the max, or a unit other than °F.
- **Wording.** Taken from each event's own source phrase: NWS ("the National Weather
  Service's Climatological Report (Daily)") or TWC ("The Weather Company").
  - The fallback by date (≤ 08-13 NWS, else TWC) would apply only to an event with no readable
    leg. **No event in scope needed it.**
- **Station** per series comes from `src/sibyl/research/weather_v4/stations.py` (`BY_SERIES`).
  It is checked against the CLI code that the TWC-era rules text names (`CLIxxx` =
  `CLI` + ICAO[1:]): **0 mismatches** across every leg in scope (both tables).
- **CLI** comes from the v4 capture's IEM `json/cli.py` station-year snapshots,
  `/home/sibyl/sibyl/data/v4_forward/capture/cli/<stamp>/<ICAO>_2026.json.gz`. There are
  19 snapshots, the first `20261003T171820Z` and the newest `20261030T171845Z`.
  - **Latest issuance:** the day's high in the newest snapshot.
  - **First issuance (method):** the high in the earliest snapshot stamped at or after the
    day's readiness instant (D+1 17:00Z) that carries the day. This is the capture's own
    `cli_history` rule.
  - A day before the capture began (2026-10-02) therefore has a "first" taken weeks later: it
    is the first the capture **saw**, not the first the NWS issued.
- **E4** (#2445): more than one issuance for the day with first ≠ latest, and the venue YES
  set equal to the set the FIRST issuance implies.
- **Units.** Each event is compared as a set: the venue's YES tickers vs the CLI-implied YES
  tickers, over the legs present. Each rung is also compared on its own: the venue's result vs
  the implied result.
- **Ladder complete.** The readable legs form the venue's partition: one less tail, contiguous
  whole-degree 'between' rungs, and one greater tail.

Query time: `query_at` 2026-10-30T17:48:53Z, finished 17:48:55Z; CLI snapshot
`20261030T171845Z`. The committed bytes of the script (after a type-only refactor) were re-run
at 2026-10-30T18:05:20Z. Every count and detail row was identical (census, per-series tables
and detail list compared as JSON).

## Results

### Weather-20, `weather_research_determination` (event days 2026-10-07..10-28; all TWC-worded)

Census: `not_settled` 1 (KXHIGHTMIN 2026-10-27, a leg `closed`), `no_verdict` 0.

#### The 15 series outside `venue_determination`

| series | wording | in scope | compared | agree | disagree | no_cli | rules_unreadable | rungs agree | ladder complete |
|---|---|---|---|---|---|---|---|---|---|
| KXHIGHAUS | TWC | 21 | 21 | 21 | 0 | 0 | 0 | 126 of 126 | 21 |
| KXHIGHPHIL | TWC | 21 | 21 | 21 | 0 | 0 | 0 | 126 of 126 | 21 |
| KXHIGHTATL | TWC | 21 | 21 | 21 | 0 | 0 | 0 | 126 of 126 | 21 |
| KXHIGHTBOS | TWC | 21 | 21 | 21 | 0 | 0 | 0 | 126 of 126 | 21 |
| KXHIGHTDAL | TWC | 21 | 21 | 21 | 0 | 0 | 0 | 126 of 126 | 21 |
| KXHIGHTDC | TWC | 21 | 21 | 21 | 0 | 0 | 0 | 126 of 126 | 21 |
| KXHIGHTHOU | TWC | 21 | 21 | 21 | 0 | 0 | 0 | 126 of 126 | 21 |
| KXHIGHTLV | TWC | 22 | 22 | 22 | 0 | 0 | 0 | 132 of 132 | 22 |
| KXHIGHTMIN | TWC | 20 | 20 | 20 | 0 | 0 | 0 | 120 of 120 | 20 |
| KXHIGHTNOLA | TWC | 21 | 21 | 21 | 0 | 0 | 0 | 126 of 126 | 21 |
| KXHIGHTOKC | TWC | 21 | 21 | 21 | 0 | 0 | 0 | 126 of 126 | 21 |
| KXHIGHTPHX | TWC | 22 | 22 | 22 | 0 | 0 | 0 | 132 of 132 | 22 |
| KXHIGHTSATX | TWC | 21 | 21 | 21 | 0 | 0 | 0 | 126 of 126 | 21 |
| KXHIGHTSEA | TWC | 22 | 22 | 22 | 0 | 0 | 0 | 132 of 132 | 22 |
| KXHIGHTSFO | TWC | 22 | 22 | 22 | 0 | 0 | 0 | 132 of 132 | 22 |
| **15 series** | TWC | **318** | 318 | **318 of 318** | 0 | 0 | 0 | **1,908 of 1,908** | 318 |

NWS-worded events of the 15: **none in scope**. The research table starts at event day
2026-10-07, after the wording switch.

#### The core 5, as the research table holds them (same window)

| series | in scope | agree | rungs agree | ladder complete |
|---|---|---|---|---|
| KXHIGHCHI | 21 | 21 | 126 of 126 | 21 |
| KXHIGHDEN | 22 | 22 | 132 of 132 | 22 |
| KXHIGHLAX | 22 | 22 | 132 of 132 | 22 |
| KXHIGHMIA | 21 | 21 | 126 of 126 | 21 |
| KXHIGHNY | 21 | 21 | 126 of 126 | 21 |
| **total** | **107** | **107 of 107** | 642 of 642 | 107 |

All 20 series: **425 of 425** events agree, and 2,550 of 2,550 rungs.

The core-5 tickers that both tables hold were compared, each table's latest usable row
(query `2026-10-30 17:49:12Z`). **613 of 613** are decided in both, and all 613 have the same
result. The research table holds 642 core-5 tickers; 29 of them are absent from
`venue_determination`.

### Core 5, `venue_determination` (re-run with the same script, events 2026-07-01..10-29)

Census: `not_settled` 9 (events 10-30 and 10-31, legs `active`). `no_verdict` 22: KXHIGHDEN
and KXHIGHNY for 07-01..07-11, where every leg is an HTTP 404 `unverifiable` row.

| series | wording | in scope | compared | agree | disagree | no_cli | rules_unreadable | rungs agree | ladder complete |
|---|---|---|---|---|---|---|---|---|---|
| KXHIGHCHI | NWS | 28 | 28 | 28 | 0 | 0 | 0 | 151 of 151 | 11 |
| KXHIGHDEN | NWS | 33 | 33 | 33 | 0 | 0 | 0 | 172 of 172 | 13 |
| KXHIGHLAX | NWS | 28 | 28 | 28 | 0 | 0 | 0 | 155 of 155 | 16 |
| KXHIGHMIA | NWS | 28 | 28 | 28 | 0 | 0 | 0 | 145 of 145 | 5 |
| KXHIGHNY | NWS | 33 | 33 | 33 | 0 | 0 | 0 | 185 of 185 | 20 |
| **NWS total** | | **150** | 150 | **150 of 150** | 0 | 0 | 0 | 808 of 808 | 65 |
| KXHIGHCHI | TWC | 77 | 77 | 77 | 0 | 0 | 0 | 445 of 445 | 60 |
| KXHIGHDEN | TWC | 77 | 77 | 77 | 0 | 0 | 0 | 429 of 429 | 49 |
| KXHIGHLAX | TWC | 77 | 77 | 77 | 0 | 0 | 0 | 441 of 441 | 59 |
| KXHIGHMIA | TWC | 77 | 77 | 76 | 1 | 0 | 0 | 436 of 438 | 53 |
| KXHIGHNY | TWC | 77 | 77 | 77 | 0 | 0 | 0 | 410 of 410 | 28 |
| **TWC total** | | **385** | 385 | **384 of 385** | 1 | 0 | 0 | 2,161 of 2,163 | 249 |

All core-5 events: **534 of 535** agree; 2,969 of 2,971 rungs agree. (Corrected in the 2026-10-31 addendum below: 533 of 534 compared, plus 1 incomplete.)

Compared with 0c's run of 2026-10-29 (snapshot `20261029T171900Z`): NWS was 150 of 150 then
and is unchanged. TWC was 379 of 380 and is now 384 of 385. The 5 new events are the 5 series'
2026-10-29, now settled, and all 5 agree.

## Disagreements and the E4 list

One disagreement in all scopes: **KXHIGHMIA 2026-08-29** (TWC-worded, core 5,
`venue_determination`).

| field | value |
|---|---|
| venue YES ticker | `KXHIGHMIA-26AUG29-B90.5` ("between 90-91°") |
| CLI-implied YES (latest issuance, 85) | `KXHIGHMIA-26AUG29-T88` ("less than 88°") |
| CLI latest issuance high | 85 (snapshot `20261030T171845Z`) |
| CLI first issuance high, capture method | 85: earliest post-readiness snapshot `20261003T171820Z`, 35 days after the day. The capture began 2026-10-02 and shows ONE value for this day. |
| CLI first issuance high, #2445 record | 90 then 85. This is two morning CLI issuances: `forward.py` docstring, #2445, and 0c's audit. It is not reproducible from the capture's snapshots. |
| E4 (first ≠ latest and venue = first) | **yes per the #2445 record** (first 90 implies B90.5 = the venue's YES); **not determinable from the capture's own history** (it saw only 85) |
| ladder | 5 legs in `venue_determination`: T88 "less than 88" no, B88.5 no, B90.5 **yes**, B92.5 no, B94.5 no (read-only query 2026-10-30). No greater tail, so not a complete partition. `rung_agree` 3 of 5: the venue and the CLI disagree on T88 and B90.5. |

E4 list, events where the capture history shows first ≠ latest and the venue = first:
**0 of 960** in-scope events (535 core 5 + 425 research). The single E4 event known
(MIA 08-29) predates the capture.

Weather-20: **0 disagreements**, so no E4 rows.

## Addendum 2026-10-31: re-run after PR #2761 fold 2

Fold 2 adds the class `incomplete` to the script: an event whose legs read hold neither the venue's YES rung nor the CLI-implied rung, so both YES sets are empty. It used to be counted as agree. Fold 2 also stops an E4 flag from resting on an empty venue YES set, and loads the CLI file of every year from `--since` through the query.

I re-ran the committed script, read-only, at 2026-10-31T01:59:52Z. CLI snapshots: 19, the first 20261003T171820Z and the newest 20261030T171845Z.

| table | in scope | compared | agree | disagree | incomplete | E4 | no_cli | rules_unreadable | rungs agree |
|---|---|---|---|---|---|---|---|---|---|
| core 5 (`venue_determination`) | 535 | 534 | **533 of 534** | 1 | **1** | 0 | 0 | 0 | 2,966 of 2,968 |
| 20 series (`weather_research_determination`) | 445 | 445 | **445 of 445** | 0 | 0 | 0 | 0 | 0 | 2,670 of 2,670 |

- **Core 5.** The one incomplete event is KXHIGHDEN, NWS-worded, which the earlier run counted as agree. The one disagreement is still KXHIGHMIA 2026-08-29. The core-5 headline is therefore **533 of 534 compared events agree, plus 1 incomplete**, not 534 of 535.
- **20 series.** 445 events are in scope, up from 425, because more event days have settled since the first run. All 445 agree.

## Caveats (what these numbers do not show)

- **Window.** The weather-20 verdicts cover only event days 2026-10-07..10-28: 22 days, all
  TWC-worded. Nothing here speaks to the 15 series under NWS wording.
- **First issuance.** The capture takes one CLI snapshot a day, at about D+1 17:18Z, after the
  morning issuances. The MIA 08-29 pair (90, then 85) were both morning issuances, so even for
  a day inside the capture window, two issuances on one morning collapse to the latest. The
  "first" here is the first the capture **saw**.
- **Incomplete core-5 ladders.** `venue_determination` holds only the legs the paper book
  touched: 314 of 535 core-5 events are complete partitions.
  - An event agrees on the legs present. If the YES rung is absent, it agrees trivially when
    the CLI also implies no present leg.
  - The research table's ladders are complete in 425 of 425 events.
- **Same-day CLI.** The CLI snapshot is IEM's view of the NWS CLI. It was not cross-read
  against the NWS product text, nor against TWC's own number, which no source here holds. The
  TWC era's settlement source is The Weather Company. Agreement with the NWS CLI is an
  observation about these 960 events, not a statement of what the venue reads.
- **Settled only.** Unsettled and no-verdict events are excluded, and are counted in each
  census.
