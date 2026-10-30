# Crypto holdout exposure audit (2026-10-29)

**Status:** repo side recomputed at `03a88c21d` (PR #2758 fold 2, rebased onto `51c7b83b8`); DB side **run by the operator 2026-10-30** (results below).
**Ruling:** ADR-032 Amendment 2026-10-29 (c) (`docs/adr/032-hunt-error-budget.md`).

> Operator decision, verbatim: "Keep it, disclose, require forward" (dro, 2026-10-29, on the crypto holdout's exposure; relayed by the PM session).

## Scope ruling

The crypto holdout is **2026-06-22..2026-10-19** America/New_York (H = 120 days; 2026-07-15 is excluded from the store), from `configs/hunt/crypto_split.toml` (byte-frozen, sha256 `64c30318323eb84a66e4d5176397a93fcb6e6e058b6525a8a8e950a4fc259f64`). TRAIN is 2024-10-25..2026-06-21; for a crypto spec it effectively starts at `hunt_crypto.CRYPTO_RULE_REGIME_START`, 2025-05-09 00:00 ET (Amendment (b)). Forward is 2026-10-20 on.

The holdout is **kept**. Its exposure is **disclosed** here. For crypto, the holdout certifies **generator non-adaptivity only**: the generator is barred from seeing it (the steering ban below makes that a refusal, not a convention). It does **not** certify that no human or system ever saw 2026-06-22..2026-08-29 in aggregate. So a crypto validate PASS is a validate step only, and a **forward** confirmation is required before any claim or promotion.

## What was exposed

- **gmk's `alpha_event_ledger`** holds crypto predictions and settlements through 2026-08-29: the live crypto paper loop ran then. The operator's run (below) puts the exposed days at **2026-06-28..2026-08-29**: 63 of the window's 120 ET days, 1,875,551 rows.
- **The repo** carries holdout-dated KXBTC/KXETH tickers in 75 tracked files at `03a88c21d`, among them 3 fixtures. (Correction, fold 2: this said 67, computed at `ab91b1b37`, before this PR's own files existed. tau counted 74 at the PR head `2db4fa3f3`; the scanner gives 74 there too, the 67 plus this PR's 7 files that name a holdout ticker. The rebase onto `51c7b83b8` adds `tests/unit/scripts/test_crypto_train_determinations.py` from #2757, which makes 75.) Two of those fixtures carry outcome-bearing keys: `tests/unit/reality/fixtures/kxbtc_26aug2909.json` and `tests/unit/scripts/fixtures/crypto_backfill_probe_2026-10-27.json`, the latter on the excluded day only. The tables are below.
- **The generator's own prompt.** The worked FORMAT example in `src/sibyl/research/hunt_prompts/generator.md` (a weather spec) declared `inspired_by_data_seen` 2026-09-07..2026-10-11, inside the crypto holdout. The generator saw those dates as illustrative format text, never as data. Per tau's ruling of 2026-10-29, this PR first moved them to 2026-10-20..2026-10-26 (forward). That postdated the example's own `train_end` (2026-10-11), and the spec validator refused the example (`SEEN_NOT_A_RANGE`, 9 tests in `test_hunt_prompt_class.py`), so fold 2 moves them to 2026-05-11..2026-06-14, before both. `test_the_committed_generator_prompt_passes_the_checker` pins that the committed prompt passes the steering ban.

## How this audit was made (outcome-blind)

By design, the agents that built this audit ran no SQL, opened no gmk, and read no crypto venue data dated on or before 2026-10-19 (the post-run exception is disclosed at the end of this paragraph). Counting holdout-dated rows is itself a holdout read, so the DB side is written here as queries for the operator to run. (Disclosure, 2026-10-30: after the operator's run, the PM session (tau) ran three extra read-only COUNTs on gmk: Q1's window totalled, the whole crypto `alpha_event_ledger`, and the earliest crypto `venue_determination` row. They returned counts and day bounds only; no outcome column was read. The results are in the Result section.) The repo side was computed by `scripts/hunt/crypto_holdout_exposure_scan.py`, which prints paths, counts and key NAMES only, never a ticker, a strike or a value. A test feeds it a synthetic fixture with secret outcome values and asserts that none of them appears in its output (`tests/unit/scripts/test_hunt_crypto_holdout_exposure_scan.py`).

## DB side: queries (run by the operator 2026-10-30)

The queries live in `docs/process/2026-10-29-crypto-holdout-exposure.sql`, one per line, file sha256 `1483526829806d8c41f011ed3ee6960e307d252d6a05e261a2eec8037e3d2d27`. Each command below is that line inside `-c '...'`. Run them on gmk, which is in group `sibyl`. They are read-only by construction (a single `SELECT`, no outcome column selected) and enforced by `default_transaction_read_only`. String literals are dollar-quoted so each fits in the shell's single quotes. Column names come from the migrations: `039_alpha_event_ledger.py` (`domain`, `contract_id`, `predicted_at`, `settled_at`, `is_backtest`) and `069_venue_determination.py` (`requested_ticker`, `venue_result`, `fetched_at`). All five ran without error against gmk's Postgres on 2026-10-30.

**Q1** alpha_event_ledger, crypto domain, per ET day of `predicted_at`: rows predicted, of which settled (and backtest). sha256 of the query text: `ebc7a8e7815b5dd0c187e9fb47b4a8f4c0effd1b016c57c1d6bafc3227280d2b`

```sh
docker exec -e PGOPTIONS='-c default_transaction_read_only=on' sibyl-db-1 psql -U sibyl -d sibyl -c 'SELECT (predicted_at AT TIME ZONE $$America/New_York$$)::date AS et_day, COUNT(*) AS n_predicted, COUNT(*) FILTER (WHERE settled_at IS NOT NULL) AS n_settled, COUNT(*) FILTER (WHERE is_backtest) AS n_backtest FROM alpha_event_ledger WHERE domain = $$crypto$$ AND predicted_at >= $$2026-06-22 00:00 America/New_York$$::timestamptz AND predicted_at < $$2026-10-20 00:00 America/New_York$$::timestamptz GROUP BY 1 ORDER BY 1;'
```

**Q2** alpha_event_ledger, crypto domain, per ET day of `settled_at`: rows settled (and backtest). sha256 of the query text: `7fea33cd2913584559f928b1b8f967a37e9924979088f3e7c65ddaaf7bd91aef`

```sh
docker exec -e PGOPTIONS='-c default_transaction_read_only=on' sibyl-db-1 psql -U sibyl -d sibyl -c 'SELECT (settled_at AT TIME ZONE $$America/New_York$$)::date AS et_day, COUNT(*) AS n_settled, COUNT(*) FILTER (WHERE is_backtest) AS n_backtest FROM alpha_event_ledger WHERE domain = $$crypto$$ AND settled_at >= $$2026-06-22 00:00 America/New_York$$::timestamptz AND settled_at < $$2026-10-20 00:00 America/New_York$$::timestamptz GROUP BY 1 ORDER BY 1;'
```

**Q3** alpha_event_ledger, any domain, per ET day the KXBTC*/KXETH* `contract_id` itself dates (catches a holdout event predicted before 06-22): rows, of which settled. sha256 of the query text: `102ca2ba5721206222d0bc6e86219540e84363e9a0f9318b5fef8a604dd017bb`

```sh
docker exec -e PGOPTIONS='-c default_transaction_read_only=on' sibyl-db-1 psql -U sibyl -d sibyl -c 'SELECT d AS et_day, COUNT(*) AS n_rows, COUNT(*) FILTER (WHERE settled_at IS NOT NULL) AS n_settled FROM (SELECT to_date(substring(contract_id FROM $$^KX(?:BTC|ETH)[A-Z]*-([0-9]{2}[A-Z]{3}[0-9]{2})$$), $$YYMONDD$$) AS d, settled_at FROM alpha_event_ledger WHERE contract_id ~ $$^KX(BTC|ETH)[A-Z]*-[0-9]{2}[A-Z]{3}[0-9]{2}$$) t WHERE d BETWEEN DATE $$2026-06-22$$ AND DATE $$2026-10-19$$ GROUP BY 1 ORDER BY 1;'
```

**Q4** venue_determination, KXBTC*/KXETH* `requested_ticker`, per ET day the ticker dates: rows, of which a venue result is present. sha256 of the query text: `27914ce13748e6fc1ccc55f86b6020d3043ff33c0077492a1eb38b0881e607b0`

```sh
docker exec -e PGOPTIONS='-c default_transaction_read_only=on' sibyl-db-1 psql -U sibyl -d sibyl -c 'SELECT d AS et_day, COUNT(*) AS n_rows, COUNT(*) FILTER (WHERE has_result) AS n_with_result FROM (SELECT to_date(substring(requested_ticker FROM $$^KX(?:BTC|ETH)[A-Z]*-([0-9]{2}[A-Z]{3}[0-9]{2})$$), $$YYMONDD$$) AS d, (venue_result IS NOT NULL AND venue_result <> $$$$) AS has_result FROM venue_determination WHERE requested_ticker ~ $$^KX(BTC|ETH)[A-Z]*-[0-9]{2}[A-Z]{3}[0-9]{2}$$) t WHERE d BETWEEN DATE $$2026-06-22$$ AND DATE $$2026-10-19$$ GROUP BY 1 ORDER BY 1;'
```

**Q5** venue_determination, KXBTC*/KXETH* `requested_ticker`, per ET day of `fetched_at` inside the holdout: rows fetched. sha256 of the query text: `3eae60bca871dd225770b4933aa55e690039b671ee8a731c63ad897d01d6654d`

```sh
docker exec -e PGOPTIONS='-c default_transaction_read_only=on' sibyl-db-1 psql -U sibyl -d sibyl -c 'SELECT (fetched_at AT TIME ZONE $$America/New_York$$)::date AS et_day, COUNT(*) AS n_rows FROM venue_determination WHERE requested_ticker ~ $$^KX(BTC|ETH)$$ AND fetched_at >= $$2026-06-22 00:00 America/New_York$$::timestamptz AND fetched_at < $$2026-10-20 00:00 America/New_York$$::timestamptz GROUP BY 1 ORDER BY 1;'
```

### Result (operator run, 2026-10-30)

The operator (dro) ran these against gmk's `sibyl-db-1` on 2026-10-30, about 17:45 UTC, with `bash ~/tau-exposure.sh`. That script is the five query lines above, verbatim, each under `PGOPTIONS='-c default_transaction_read_only=on'`. The output is counts only. The full per-day output is in the session record and summarized here.

| query | sha256 | run at (UTC) | by | result |
|---|---|---|---|---|
| Q1 | `ebc7a8e7815b5dd0…` | 2026-10-30 | dro | 63 holdout ET days carry crypto predictions, **2026-06-28..2026-08-29**. n_backtest = 0 on every day. Peak day 2026-08-01: 101,112 predicted, 101,112 settled. |
| Q2 | `7fea33cd29135845…` | 2026-10-30 | dro | 62 ET days carry crypto settlements, 2026-06-29..2026-08-29. n_backtest = 0. |
| Q3 | `102ca2ba57212062…` | 2026-10-30 | dro | 62 holdout ET days carry KXBTC*/KXETH* contract_ids, dated by the ticker, 2026-06-29..2026-08-29. Almost all are settled; the largest gaps are 07-01 (8,720 rows, 8,638 settled) and 07-05 (1,731 rows, 1,560 settled). |
| Q4 | `27914ce13748e6fc…` | 2026-10-30 | dro | **0 rows.** venue_determination holds no KXBTC/KXETH ticker dated in the holdout. |
| Q5 | `3eae60bca871dd22…` | 2026-10-30 | dro | **0 rows.** venue_determination fetched no KXBTC/KXETH row during the holdout. |

**Totals** (tau's follow-up COUNTs, disclosed above, run 2026-10-30):
- **Q1's window:** 1,875,551 crypto `alpha_event_ledger` rows, of which 1,875,297 settled, on 63 distinct ET days from 2026-06-28 to 2026-08-29.
- **The whole crypto ledger, unbounded.** Exact query text, run through `psql -At` under `default_transaction_read_only`:

  ```sql
  SELECT COUNT(*), MIN((predicted_at AT TIME ZONE 'America/New_York')::date), MAX((predicted_at AT TIME ZONE 'America/New_York')::date) FROM alpha_event_ledger WHERE domain='crypto';
  ```

  It returned `1875551|2026-06-28|2026-08-29`. So every crypto row in the ledger, as of this run, falls inside the holdout window.
- **Crypto `venue_determination`, unbounded.** Exact query text, run the same way:

  ```sql
  SELECT COUNT(*), MIN((fetched_at AT TIME ZONE 'America/New_York')::date), MIN(substring(requested_ticker FROM '^KX(?:BTC|ETH)[A-Z]*-([0-9]{2}[A-Z]{3}[0-9]{2})')) FROM venue_determination WHERE requested_ticker ~ '^KX(BTC|ETH)';
  ```

  It returned `81340|2026-10-25|26OCT23`.
  - The earliest fetch is 2026-10-25.
  - The third column is a TEXT minimum over the ticker's date token, so it cannot by itself rule out a `26SEP…` ticker; Q4's 0 holdout-dated tickers does. Together they put the earliest event at 2026-10-23.

**Reading.**
- **Exposed in the DB:** holdout days **2026-06-28..2026-08-29**, 63 of the window's 120 ET days, the excluded 2026-07-15 among them. These counts show that the rows exist; they do not show who saw them. The disclosure that humans and agents saw these days in aggregate (dashboards, sessions) is the operator ruling's premise, not a measurement. Keeping it from the generator is enforced by the steering ban and crypto provenance (#2758), not shown by these counts.
- **No DB exposure:**
  - 2026-06-22..06-27 (6 days);
  - 2026-08-30..2026-10-19 (51 days), apart from the repo files that name tail-dated tickers (see the per-day repo table below; mostly docs and test files; the scan cannot certify which tickers are synthetic). The two outcome-bearing fixtures are NOT in the tail: `kxbtc_26aug2909.json` is dated 08-29, inside the DB-exposed range, and the 10-27 probe's keys are on the excluded day.
- **The venue-determination capture never touched the holdout.** Q4 and Q5 both return 0 rows. Its earliest crypto fetch is 2026-10-25 and its earliest event is dated 2026-10-23 (Totals above), both in forward.
- This supports Amendment 2026-10-29 (c) as recorded: the holdout certifies generator non-adaptivity only, and a holdout PASS is a validate step that forward must confirm. The 08-30..10-19 tail has no DB rows, so it offers the least opportunity for exposure. No re-split is proposed, and the toml stays byte-frozen.

## Repo side (computed at `03a88c21d`)

```sh
python scripts/hunt/crypto_holdout_exposure_scan.py           # text
python scripts/hunt/crypto_holdout_exposure_scan.py --json    # the source of these tables
```

**Grammar.** A ticker is `<SERIES>-<YY><MON><DD><HH>[-<STRIKE>]`, with SERIES a KXBTC* or KXETH* series (this is `crypto_backfill`'s `_EVENT_RE`, and `event_et_date` reads the ET date off the ticker). Matching is case-insensitive, and `_` counts for `-`, so a file name like `kxbtc_26aug2909.json` matches. A ticker counts when its ET date is in the holdout. The excluded day (2026-07-15) is listed and counted separately.

**Files.** The scan covers `git ls-files`, minus any path that the split's firewall (`holdout_path_problem`) refuses.

**Outcome keys.** These are counted for fixtures only: a path with a `fixtures` component, or a data file under `tests/`. The keys looked for are `result`, `expiration_value`, `settlement_value`, `settlement_value_dollars`, `settlement_price`, `settled_price_cents`, `settlement_ts`, `settled_at`, `settled`, `realized_value`, `outcome`, `venue_result` and `yes_settlement`. Only key names and counts are reported.

**Limits.** The scan does not tell a synthetic test ticker from a venue-sourced one. Most hits outside the fixtures are hand-written test tickers or docstring examples, and the scan cannot certify which. It also does not count bare `YYMONDD` tokens without a series prefix, or calendar dates.

**75 files** carry a holdout-dated KXBTC*/KXETH* ticker. 3 of them are fixtures.

| file | distinct tickers | distinct events | holdout ET days | of which excluded-day tickers (07-15) | name dates one | fixture outcome keys (name=count) |
|---|---:|---:|---:|---:|---|---|
| `.serena/memories/audit/crypto_p1a_degenerate_partition_2026-07-14.md` | 2 | 2 | 2 | 1 | no | (not a fixture) |
| `configs/hunt/crypto_split.toml` | 1 | 1 | 1 | 1 | no | (not a fixture) |
| `deploy/systemd-user/sibyl-crypto-determinations.timer` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `docs/SESSION_LOG.md` | 2 | 2 | 1 | 0 | no | (not a fixture) |
| `docs/VENUE_FACTS.md` | 2 | 1 | 1 | 0 | no | (not a fixture) |
| `docs/adr/032-hunt-error-budget.md` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `docs/audits/2026-08-01-data-layer-audit.md` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `docs/audits/dashboard_2026-07-17/00_verified_findings.md` | 1 | 1 | 1 | 1 | no | (not a fixture) |
| `docs/audits/dashboard_2026-07-17/measurement-honesty.md` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `docs/process/2026-09-24-prob-convention/q6_dir.out` | 6 | 6 | 4 | 0 | no | (not a fixture) |
| `docs/process/2026-09-24-prob-convention/q8_backfill_fixture_sample.out` | 22 | 12 | 7 | 4 | no | (not a fixture) |
| `docs/process/2026-10-29-crypto-holdout-exposure.md` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `docs/superpowers/plans/2026-07-14-crypto-p1b-full-ladder-recording.md` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `docs/superpowers/specs/2026-07-14-crypto-p1b-full-ladder-recording-design.md` | 2 | 2 | 2 | 0 | no | (not a fixture) |
| `docs/superpowers/specs/2026-07-17-dashboard-panel-review-design.md` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `migrations/versions/060_ael_event_model_partial_index.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `migrations/versions/070_venue_determination_expiration_value.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `scripts/hunt/crypto_holdout_exposure_scan.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `src/sibyl/domains/crypto/README.md` | 2 | 1 | 1 | 0 | no | (not a fixture) |
| `src/sibyl/domains/crypto/expiry.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `src/sibyl/domains/crypto/model.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `src/sibyl/domains/crypto/parser.py` | 6 | 4 | 4 | 0 | no | (not a fixture) |
| `src/sibyl/execution/live_trader.py` | 2 | 1 | 1 | 0 | no | (not a fixture) |
| `src/sibyl/execution/price_feed.py` | 4 | 2 | 2 | 0 | no | (not a fixture) |
| `src/sibyl/learning/alpha_event_ledger.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `src/sibyl/learning/settlement_reconciler.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `src/sibyl/reality/README.md` | 2 | 1 | 1 | 0 | no | (not a fixture) |
| `src/sibyl/reality/kalshi_determination.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `src/sibyl/research/crypto_backfill.py` | 2 | 1 | 1 | 0 | no | (not a fixture) |
| `src/sibyl/research/crypto_determinations.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `src/sibyl/research/hunt_crypto_steering.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `src/sibyl/research/weather_v4/book_registry.py` | 3 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/fixtures/prob_convention/backfill_sample_rows.json` | 22 | 12 | 7 | 4 | no | none of the listed keys |
| `tests/integration/test_backfill_prob_convention_pg.py` | 6 | 4 | 4 | 2 | no | (not a fixture) |
| `tests/integration/test_venue_determination_expiration_value.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/cli/test_crypto_settler.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/domains/crypto/test_coherent_partition.py` | 3 | 3 | 2 | 0 | no | (not a fixture) |
| `tests/unit/domains/crypto/test_expiry_basis.py` | 5 | 4 | 2 | 0 | no | (not a fixture) |
| `tests/unit/domains/crypto/test_parser.py` | 5 | 4 | 3 | 0 | no | (not a fixture) |
| `tests/unit/domains/weather/test_baseline_observations.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/domains/weather/test_ladder_cache.py` | 1 | 1 | 1 | 1 | no | (not a fixture) |
| `tests/unit/execution/test_futures_restart_seed.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/execution/test_live_trader.py` | 4 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/execution/test_live_trader_crypto_full_ladder.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/execution/test_price_feed.py` | 11 | 4 | 2 | 0 | no | (not a fixture) |
| `tests/unit/execution/test_quote_quality.py` | 4 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/execution/test_scanned_quote_recovery.py` | 2 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/execution/test_shadow_forecaster.py` | 2 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/execution/test_shadow_ledger_domain.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/execution/test_weather_quote_wire.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/learning/test_alpha_event_ledger.py` | 7 | 5 | 3 | 2 | no | (not a fixture) |
| `tests/unit/learning/test_settlement_reconciler.py` | 6 | 3 | 2 | 0 | no | (not a fixture) |
| `tests/unit/markets/test_paper_sweep_fill_mirror.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/monitoring/test_scoreboard.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/monitoring/test_scoreboard_market.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/monitoring/test_weather_observation_consumers.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/positions/test_reconcilers/test_absent_at_broker.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/reality/fixtures/kxbtc_26aug2909.json` | 5 | 1 | 1 | 0 | yes | `expiration_value`=4, `result`=4 |
| `tests/unit/reality/test_kalshi_determination.py` | 2 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/research/test_crypto_determinations.py` | 11 | 6 | 1 | 0 | no | (not a fixture) |
| `tests/unit/research/test_hunt_crypto_holdout_firewall.py` | 6 | 5 | 3 | 1 | no | (not a fixture) |
| `tests/unit/research/test_hunt_crypto_holdout_load.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/research/test_hunt_crypto_split.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/research/test_hunt_crypto_steering.py` | 10 | 8 | 5 | 1 | no | (not a fixture) |
| `tests/unit/research/test_hunt_crypto_terms.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/research/weather_v4/test_book_registry.py` | 8 | 3 | 1 | 0 | no | (not a fixture) |
| `tests/unit/scripts/fixtures/crypto_backfill_probe_2026-10-27.json` | 10 | 1 | 1 | 10 | no | `expiration_value`=18, `result`=18, `settlement_ts`=18, `settlement_value_dollars`=18 |
| `tests/unit/scripts/test_crypto_backfill.py` | 8 | 7 | 7 | 2 | no | (not a fixture) |
| `tests/unit/scripts/test_crypto_book_recorder.py` | 5 | 3 | 1 | 0 | no | (not a fixture) |
| `tests/unit/scripts/test_crypto_capture_determinations.py` | 3 | 3 | 1 | 0 | no | (not a fixture) |
| `tests/unit/scripts/test_crypto_train_determinations.py` | 2 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/scripts/test_edge_services_stale_spot.py` | 1 | 1 | 1 | 0 | no | (not a fixture) |
| `tests/unit/scripts/test_hunt_crypto_holdout_exposure_scan.py` | 8 | 6 | 6 | 1 | no | (not a fixture) |
| `tests/unit/scripts/test_hunt_crypto_rule_regime_count.py` | 2 | 2 | 2 | 0 | no | (not a fixture) |
| `tests/unit/scripts/test_hunt_look_reader_crypto.py` | 2 | 2 | 1 | 0 | no | (not a fixture) |

**35 holdout ET days** are named by at least one ticker:

| ET day | files | distinct tickers |
|---|---:|---:|
| 2026-06-22 | 4 | 4 |
| 2026-06-29 | 4 | 5 |
| 2026-07-01 | 4 | 4 |
| 2026-07-02 | 3 | 2 |
| 2026-07-03 | 5 | 15 |
| 2026-07-04 | 3 | 4 |
| 2026-07-05 | 5 | 7 |
| 2026-07-06 | 3 | 4 |
| 2026-07-07 | 1 | 1 |
| 2026-07-08 | 1 | 1 |
| 2026-07-11 | 1 | 1 |
| 2026-07-12 | 1 | 1 |
| 2026-07-13 | 1 | 1 |
| 2026-07-14 | 14 | 16 |
| 2026-07-15 (excluded day) | 13 | 23 |
| 2026-07-16 | 4 | 5 |
| 2026-07-23 | 1 | 1 |
| 2026-08-01 | 5 | 9 |
| 2026-08-02 | 1 | 1 |
| 2026-08-03 | 1 | 1 |
| 2026-08-05 | 1 | 1 |
| 2026-08-10 | 4 | 4 |
| 2026-08-27 | 3 | 2 |
| 2026-08-29 | 19 | 14 |
| 2026-08-30 | 1 | 1 |
| 2026-09-01 | 1 | 1 |
| 2026-09-17 | 6 | 5 |
| 2026-09-21 | 6 | 15 |
| 2026-09-30 | 1 | 1 |
| 2026-10-01 | 1 | 1 |
| 2026-10-03 | 1 | 1 |
| 2026-10-09 | 1 | 1 |
| 2026-10-15 | 1 | 1 |
| 2026-10-16 | 1 | 1 |
| 2026-10-19 | 3 | 4 |

## Consequences (ADR-032 Amendment 2026-10-29 (c))

1. **Generator non-adaptivity is enforced.** `sibyl.research.hunt_crypto_steering.check_generator_text` refuses with `CRYPTO_HOLDOUT_STEERING` when crypto generator-facing text contains any of these:
   - a holdout-dated KXBTC/KXETH ticker or `YYMONDD` event token;
   - a calendar date in the holdout: ISO (any of `-` `/` `_` `.`), compact, US, D/M or month-name form (two-digit years included), or as an epoch second or millisecond. A timestamp with an offset or `Z` is read on its ET day;
   - a month, quarter, half or season that overlaps the holdout (fold 2: an overlapping month such as June 2026 refuses);
   - a range of any two date expressions, or a JSON `{start, end}` object, whose span overlaps the holdout.

   It is wired at `hunt_cycle.generator_request`, at `hunt_cycle.run_cycle` (the red team's state brief), at `hunt_packets.write_packet` (wired for later: crypto is not yet a packet domain) and at freeze (`hunt.freeze_problems`, over the canonical crypto spec and card). A static test pins the cycle and packet set.
2. **A crypto validate's spec must come from a recorded cycle** (fold 2). `run_spec --validate --from-cycle RUN_DIR` is required for crypto. Freeze checks, before any ledger read, that the run dir's manifested generator request passes the ban, and that its raw reply and `survivors.jsonl` hold this spec's canonical bytes. Otherwise it refuses `CRYPTO_SPEC_NOT_FROM_CYCLE`. The charge records `reason_detail.provenance`, which is not generator-visible. The non-adaptivity claim is scoped to these cycle specs (ADR-032 (c), "Which specs the non-adaptivity claim covers").
3. **A crypto validate PASS is not a claim.** Under ADR-032 §5, a validate PASS's only consumer in the code is the forward charge (`hunt._promoted`, read at freeze). No registry, shadow or promotion path reads a hunt verdict. Forward confirmation is therefore already the only road from a crypto PASS, so no new guard was added. Any future consumer of a crypto validate PASS must require that spec's forward PASS.
4. **The fixtures stay.** They are disclosed, not deleted. No test may build a crypto holdout outcome into a generator-facing text; the steering ban refuses one.
