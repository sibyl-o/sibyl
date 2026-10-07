# G2 rest-cell fixtures: real rows (#G2 rest cell, ADR-026 amendment 2026-10-07)

`real_events_20261007.json` holds, for two weather events, the scored pass (the latest
pre-cutoff pass of the `weather_baseline` record-only cohort in `alpha_event_ledger`) and
every `venue_determination` capture of the event's legs. It was read on gmk (production,
read-only) at 2026-10-07T13:48:13Z by `/tmp/g2sim/fixtures.py` (sibyl-26), HEAD fa90a22a9.

- `WX:DAILY_HIGH:2026-09-30:NY`: 5 legs priced, S = 0.9223, the YES is B74.5. The
  venue's upper tail was never priced (no bid: the cohort skips a one-sided touch) and so
  never captured: the MISSING leg. On the persisted 10-05 round this event alone sent G2's
  max-stat crit to 699.28.
- `WX:DAILY_HIGH:2026-09-23:DEN`: 5 legs priced, S = 0.8804, the YES is T76. All 6 legs
  are captured; T83 is known but unpriced, so the existing rest cell already holds it. It
  is the unchanged control.

sha256 of `json.dumps(events, sort_keys=True)`:
`9ceb64233794a4ffcb55b08b02c7b088be8d55c4f8d76df1b449210a008c2790` (re-derived by
`test_weather_g2_rest_cell.py::test_the_fixture_is_the_captured_rows`).

`round1_20261005.json` is the input of the persisted round 1 (`round_at`
2026-10-05T06:44:27.793532+00:00): for each of its 30 events, the scored pass and one row
for every other leg the cohort priced in any pass (the scorer counts every priced leg as a
leg of its event), and every `venue_determination` capture of the event's legs fetched at
or before the round, as (status, result). Read on gmk (production, read-only) on
2026-10-07 by `/tmp/g2sim/fixtures2.py`. Built through gmk's own loader, these rows
reproduce the persisted matrix exactly (crit 699.2812); with the rest cell, crit 1.9973.

sha256 of `json.dumps(fixture, sort_keys=True)`:
`7e43e47134cacd5d2cbd6e7e6557e6f562a1b163279c90e74c3efb38fdeb6f4b`.
