# NFL terms fixture: where each byte came from

## `terms_20261021T231831Z.ndjson`: VENUE TEXT, captured rows

78 rows of `scripts/hunt/sql/nfl_terms.sql` output, read on gmk at **2026-10-21 23:18:31Z**
(`date -u` on gmk in the same ssh call), one JSON object per line: the exact lines the
packet builder's `Session.objects` parses (`SELECT row_to_json(z)::text FROM (<query>) z`,
psql `-X -q -A -t`). Not hand-edited. Every row's text is the venue's `rules_primary` /
`rules_secondary` as stored by the hourly prop capture in `nfl_prop_market_terms`
(migration 075); all 78 were first observed 2026-10-21 23:07:37-38Z.

The file is `.ndjson`, not `.jsonl`, only because the repo `.gitignore` ignores `*.jsonl`;
the bytes are the psql output unchanged (renamed, sha256 below).

How it was read (read-only; no Kalshi call):

```
ssh gmk "docker exec -i sibyl-db-1 psql -U sibyl -d sibyl -X -q -A -t -v ON_ERROR_STOP=1 \
  -v train_end=2026-10-25 -v as_of=2026-10-26T00:00:00Z" < stdin.sql
```

`stdin.sql` = `SET default_transaction_read_only = on;` then `BEGIN READ ONLY; ...
ROLLBACK;` around (`build_packets.read_only_script`):

```
SELECT j FROM (SELECT row_to_json(z)::text j, z.* FROM (
<scripts/hunt/sql/nfl_terms.sql as load_sql returns it>
) z) w WHERE split_part(w.ticker,'-',1)||'-'||split_part(w.ticker,'-',2)||'-'||split_part(w.ticker,'-',3) IN (
 'KXNFLPASSTDS-26OCT22NECHI-CHICWILLIAMS18','KXNFLPASSTDS-26OCT25CINBAL-CINJBURROW9',
 'KXNFLPASSYDS-26OCT22NECHI-CHICWILLIAMS18','KXNFLPASSYDS-26OCT25CINBAL-CINJBURROW9',
 'KXNFLPASSYDS-26OCT25MIANYJ-NYJGSMITH7','KXNFLREC-26OCT22NECHI-CHICKMET85',
 'KXNFLRECYDS-26OCT22NECHI-CHICKMET85','KXNFLRECYDS-26OCT25CINBAL-CINCBROWN30',
 'KXNFLRSHYDS-26OCT22NECHI-CHICWILLIAMS18','KXNFLRSHYDS-26OCT25CINBAL-BALDHENRY22',
 'KXNFLTD-26OCT22NECHI-CHICHIDST','KXNFLTD-26OCT25CINBAL-BALBALDST')
ORDER BY w.ticker COLLATE "C", w.observed_at
```

The window (`train_end` 2026-10-25, `as_of` 2026-10-26) is chosen so the captured games
(2026-10-22 and 2026-10-25 ET) are TRAIN games; under the window of the packet week of the
capture (`train_end` 2026-10-18) the same query returns 0 rows.

Sample rule: every ladder (series-event-player) that is the first in C order for its
(series, game date), plus the `KXNFLPASSYDS-26OCT25MIANYJ-NYJGSMITH7` ladder (the PM's
sample ticker). The unsampled run of the same query returned 2,254 rows, and all 78 sampled
lines are byte-identical lines of it. The sample covers all 6 series (KXNFLPASSTDS 10,
KXNFLPASSYDS 28, KXNFLREC 3, KXNFLRECYDS 13, KXNFLRSHYDS 22, KXNFLTD 2) and so every
distinct template: across the 2,254 rows each series has exactly 1 primary template and 1
secondary template once player, teams, date and N are replaced. The 491 distinct RAW
secondary texts differ only in those fields, and the fixture does not carry all of them.

| file | rows | sha256 |
|---|---|---|
| `terms_20261021T231831Z.ndjson` | 78 | `4a783823965f1cd818926f0f2a267ad4abc20b67a8d5c15da081925fa0d408ed` |

`tests/unit/research/test_hunt_nfl_terms.py::test_the_fixture_is_the_captured_bytes`
re-derives the sha256. `floor_strike` / `n_floor_strikes` come from the ticker's live
`nfl_prop_ladder_snapshots` rows (the query's `t` CTE), not from the ticker suffix.
