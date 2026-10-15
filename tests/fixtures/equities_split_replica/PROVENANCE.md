# Equities walk-forward split replica dates (#2143, window purge)

`rows_per_date.csv` is the per-date row count of gmk's equities training panel: one line
per sample date (`as_of`, the panel's own UTC timestamp, 04:00 or 05:00 = midnight ET
across DST) and the number of (ticker, date) rows on it. That is everything
`EquitiesModelTrainer._walk_forward_split` reads: it cuts on the `date` index level
only, so these counts determine every split size exactly.

- Source: `/home/sibyl/sibyl/data/equities/training_panel.parquet` on gmk, as written by
  the 2026-10-12 val_years=3 weekly-recipe run at head df394c645 (log line: "Dumped
  training panel ... rows=113635, features=546, tickers=439"; file mtime
  2026-10-12T21:19:21Z, 117,047,983 bytes).
- The 2026-10-14 equities-geometry workflow (data-span lane) copied that file to its
  scratch directory. The copy has the same 117,047,983 bytes as the size gmk's `ls`
  reported, and its sha256 is
  `9e1cbf1a1231379878cb929fbd93ec739fde73b64e512947811689c4cef1625e`. No gmk-side
  sha256 was taken. This CSV was generated on 2026-10-15 from the copy's `as_of` column
  (`value_counts().sort_index()`). It matches the lane's own `rows_per_date.csv` on
  every date.
- 262 dates, 2020-07-27 to 2025-10-06, 113,635 rows. The tests assert both totals, so
  an edited fixture fails loudly.
- This file's sha256:
  `cdd52bca9b87a84ceee9805e1bc7c451c26c8f43197717617400d3abde6ad7a3`.

The fixture reproduces the run's logged split exactly. Its log line reads "Split: 5629
train, 39480 val_es, 4818 val_cal, 21472 test", and
`test_off_the_split_is_todays_split[vy3_tm12_logged]` pins those four numbers. It
carries no tickers, features or labels.
