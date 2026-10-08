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

`round1_persisted_matrix_20261005.json` is round 1's family matrix AS GMK PERSISTED IT
(pre-fix: 30 events, 12 digests, NY 09-30 at 5 cells, crit 699.2812), copied verbatim from
`state["family_matrices"]["2026-10-05T06:44:27.793532+00:00"]` of
`data/research/tournament_state_weather_venue_v3.json` on gmk (production, read-only) at
2026-10-07T16:15:47Z; the state file's sha256 was
`c37751ce9cb79768fef3ac11aa89ec61264e070bcba3295d701b96c649c0f249`. The re-score runbook's
tests use it as the persisted round the re-score is pinned to (G2b, RB4).

sha256 of `json.dumps(matrix, sort_keys=True)`:
`3cc9a0474ea373b2967c25d6c4d84e8c947f15011447c626c1863c9b704c0bfb` (re-derived by
`test_weather_rescore_round.py::test_the_persisted_matrix_is_gmks_round_1`).

`round1_g2a_matrix_20261005.json` is round 1's family matrix as the G2a rule (#2500,
ADR-026 amendment 2026-10-07: b_base = the raw incumbent's event Brier) computes it from
`round1_20261005.json`'s real rows: the matrix the 2026-10-11 re-score will record (crit
1.997284281371891, 12 θ x 30 events). Frozen 2026-10-08 at origin/main 8aef907cc, before
#2498 moved the comparator, by `score_family_round` on those rows (sibyl-26). The G2b
runbook's tests pin their round-1 approved change against it; #2498's tests use it as the
"before".

sha256 of `json.dumps(matrix, sort_keys=True)`:
`9ea1ebe04a50960baf2f6d5a23f46890d4a6a9e3eeb9ff5cf0da22fd6600728a` (re-derived by
`test_weather_eps_identity.py::test_the_g2a_matrix_is_frozen`).
