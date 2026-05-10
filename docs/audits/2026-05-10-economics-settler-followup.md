# Economics settler follow-ups (post-2026-05-10)

After 2026-05-10's KXRATECUTCOUNT settler addition, the paper economics
settler at `src/sibyl/cli/factory.py::_make_economics_settler` handles
four contract families:

| Family | Coverage | Source |
|---|---|---|
| `KXCPI-{YY}{MON}-T{strike}` | ✅ | CPIAUCSL MoM% threshold |
| `KXPAYROLLS-{YY}{MON}-T{N}` | ✅ | PAYEMS jobs-added threshold |
| `KXFEDDECISION-{YY}{MON}-{HCI}{N}` | ✅ | DFF before/after, 5-way partition |
| `KXRATECUTCOUNT-{YY}{MON}{DD}-T{N}` | ✅ | DFF cut-count over FOMC meetings in calendar year |

Three families remain deferred (~13 open positions in the 275-zombie
audit of 2026-05-09):

## KXGDP-{YY}Q{Q}-T{N}  (6 open)

Needs BEA quarterly real-GDP-growth annualised %. Not currently in
`MACRO_SERIES`. Two options:
- Add `A191RL1Q225SBEA` (real GDP, % change from preceding period,
  annualised) to `src/sibyl/domains/shared/macro_provider.py`
  `ALL_FRED_SERIES` and the FRED ingest pipeline; settle on advance/
  second/third release dates from the BEA schedule.
- Or use FRED `GDPC1` levels and compute QoQ% inline.

Estimated effort: ~2 hours including tests + parquet ingest wiring.

## KXFEDCOMBO-{YY}{MON}-{rate_change}-T{dissent_threshold}  (4 open)

Combo contract: settles on (Fed rate decision matches `rate_change`)
AND (number of dissenting FOMC votes >= `dissent_threshold`). Rate
half is already covered by KXFEDDECISION semantics. Dissent half needs
a new data source — FOMC vote counts are in the meeting minutes
(typically released 3 weeks after the meeting), or scrapeable from
federalreserve.gov/monetarypolicy/fomcminutes.htm.

Estimated effort: ~4 hours including FOMC-minutes ingest + per-meeting
dissent table.

## KXLCPIMAXYOY-{YY}-P{N}  (3 open)

"Max monthly CPI YoY for calendar year YY does not exceed N%."
Settles at year end. Compute monthly YoY% from CPIAUCSL for each month
of `year`, take max, compare to threshold. Direction is fixed (above)
per parser convention.

Estimated effort: ~1 hour. Lowest lift of the three — same data source
as KXCPI. Probably the next one to land.

## Operator note

These positions will continue to accumulate on the paper economics
trader until settled. They do not block the flywheel — the trader can
keep opening new contracts of supported types. Run a manual paper-state
check periodically:

```bash
ssh gmk "psql -h 127.0.0.1 -U sibyl -d sibyl -c \"
  SELECT split_part(contract_id, '-', 1) AS family, COUNT(*) AS open_count
  FROM paper_positions WHERE domain='economics' AND status='OPEN'
  GROUP BY 1 ORDER BY 2 DESC;
\""
```

Compare to the 2026-05-09 baseline (see synthesis doc on branch
`docs/strategic-synthesis-2026-05-09`):

| Family | 2026-05-09 baseline | After 2026-05-10 patches |
|---|---|---|
| KXPAYROLLS | 118 | settles as PAYEMS releases |
| KXFEDDECISION | 61 | settles 2d after each meeting |
| KXCPI | 62 | settles as CPIAUCSL releases |
| KXRATECUTCOUNT | 21 | settles 2026-12-31 + 2d |
| KXGDP | 6 | **deferred** |
| KXFEDCOMBO | 4 | **deferred** |
| KXLCPIMAXYOY | 3 | **deferred** |

Total deferred: 13/275 (~5%). Acceptable until the next focused
economics session.
