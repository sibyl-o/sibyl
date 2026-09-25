# Recorded probability convention: design, reviewed against `MEASUREMENT_TABLE.md`

Status:
- Design APPROVED by tau (PM) on 2026-09-24, with the rulings recorded below.
- PR-1 (this change) implements §1-§4.
- PR-2 (historic backfill) and PR-3 (consumers fail closed) follow, one at a time.

## What the table changed about the problem

The lane was framed as P(YES) vs P(side). The table shows that side is mostly fixed at HEAD (`forecast_prob` is
snapshotted before the NO flip since f92f74547) and that **no historic cell is pure P_SIDE**. The failure that
remains is **event identity**: writers stamp `forecast_prob` on rows that are P(YES) of a DIFFERENT event.

- Economics CPI rows are P(YoY > T) written on month-over-month contracts.
- FED-H25 rows are P(hold).
- MLB away-team tickers carry P(home wins). That is **#2315** (open; out of this lane; not fixed here).

So **the presence of `forecast_prob` cannot be what makes a row `p_yes`**. If the ledger inferred `p_yes` from it,
economics rows written today would be labelled scoreable. The label is a DECLARATION from the code that knows which
event it priced.

## 1. A column, not a stamped field (migration 071)

Two columns and two CHECKs:
- `prob_convention TEXT NOT NULL DEFAULT 'unknown'`
- `prob_convention_basis TEXT`
- `ael_prob_convention_valid`: `prob_convention IN ('p_yes','unknown','not_p_yes','not_probability')`
- `ael_prob_convention_basis_required`: `prob_convention = 'unknown' OR (prob_convention_basis IS NOT NULL AND
  prob_convention_basis ~ '[^[:space:]]')`. No non-default label exists without a non-blank reason (tau's ruling
  (b), tightened in #2330 round 1).
  - `IS NOT NULL` alone admitted `''` and whitespace.
  - The regex is used rather than `btrim(...) <> ''` because `btrim(text)` trims only SPACES: a tab basis passed it
    (measured on a dev DB).

Why a column:

- The ledger persists no signal metadata, and every scoring consumer is SQL over the ledger.
- The CHECKs make an invalid label, or an unexplained one, unrepresentable.
- **`NOT NULL DEFAULT 'unknown'` is the fail-closed mechanism, and it stays permanently.** These rows are born
  unscoreable:
  - every historic row;
  - every row from a daemon still running pre-071 code (its INSERT omits the column);
  - every operator INSERT;
  - every future writer that forgets to declare.

  Nothing in PR-1 writes `'p_yes'` to history.
- `prob_convention_basis`: live writers stamp `writer:<producer>`, and a backfill would stamp
  `backfill:<rule>@<sha>`. A backfill rule later found wrong can then be reverted on exactly the rows it touched.

Revision number:
- `alembic heads` on the origin/main tree printed `070 (head)`.
- Open PRs claim 066 (#2082), 068 (#2233, #2236, #2260) and 069 (#2260, #2268).
- Nothing claims 071. This is re-checked immediately before the PR is opened.

**Locking.** gmk facts, verified by tau 2026-09-24 23:09:25Z: PostgreSQL 16.11; `alpha_event_ledger` is NOT a
hypertable (timescaledb 2.25.2 is installed, and `timescaledb_information.hypertables` returns 0 rows); no user
triggers; 1,134 MB.

1. ONE `ALTER TABLE` adds both columns. A constant DEFAULT is catalog-only on PG >= 11, so there is no rewrite. The
   CHECKs are added `NOT VALID` (no scan) in the same transaction, bounded by `SET LOCAL lock_timeout = '3s'`.
2. `VALIDATE CONSTRAINT` runs in an `autocommit_block`, after that transaction commits, under SHARE UPDATE
   EXCLUSIVE, which does not conflict with DML. Inside the migration transaction it would scan while still holding
   the ADD's ACCESS EXCLUSIVE and block every settle-path writer.

Measured on the dev copy `sibyl_gmk` (1,903,964 rows, 833 MB, Mac M4), inside `BEGIN … ROLLBACK`
(`time_validate.out`):

| step | time |
|---|---|
| ADD COLUMN × 2 | 5.3 ms (table size unchanged: 833 MB, so no rewrite) |
| ADD CONSTRAINT NOT VALID × 2 | 5.8 ms + 1.1 ms |
| VALIDATE × 2 | 2.53 s + 0.97 s |

Re-measured with the round-2 CHECK (the whitespace-class regex) on the same copy (`time_validate_r2.out`):

| step | time |
|---|---|
| ADD COLUMN × 2 | 4.5 ms |
| ADD CONSTRAINT NOT VALID × 2 | 1.3 ms + 0.5 ms |
| VALIDATE × 2 | 2.37 s + 0.78 s |

VALIDATE now runs under its own session `lock_timeout = '3s'`, reset in a `finally`, because `SET LOCAL` died with the
committed transaction (#2330 round 1).

On `sibyl_gmk_test` the migration ran end to end:

1. upgrade 070→071: both constraints `convalidated = t`; all 15 existing rows `unknown`; the default is
   `'unknown'::text`;
2. downgrade 071→070;
3. a re-upgrade from a simulated partial state (step 1 committed, VALIDATE not run) completed and validated both;
4. downgrade to 070 again, leaving the shared DB as found.

## 2. Values, and what a consumer does with them

| value | meaning | scoreable? |
|---|---|---|
| `p_yes` | P(this `contract_id` settles YES at the venue), declared by a producer traced to price that event | **yes, the only scoreable value** |
| `unknown` | not established (the DEFAULT) | no, refuse |
| `not_p_yes` | proven P(YES) of a DIFFERENT event: the wrong period, geometry, team or expiry (historic backfill only) | no, refuse |
| `not_probability` | not a probability (the equities rank-only NaN) | no, refuse |

There is no `p_side` value. No historic cell proved pure P(side), and forward writers emit P(YES).

**Three axes, and the column records exactly one of them.**

- `prob_convention` is **identity**: which event the value is a probability OF.
- Whether the row is an honest ex-ante forecast is **validity**. The refutation of the lead's crypto extrapolation
  (gap 1) is what forced this distinction: a post-close crypto value is still P(YES)-oriented. So `not_p_yes` never
  means "late", and a row whose orientation is proven but whose validity is suspect stays `unknown`.

`quarantined` covers only SOME validity failures, and **not timing**. Measured (tau's review point 1):

- The only in-process writer of `quarantined` is `learning/settlement_reconciler.py:164`, which quarantines aged-open
  rows on settlement evidence. Every other writer is an operator script.
- The only record-time timing guard is the sports game-start guard (`_GAME_START_GUARDED_DOMAINS`), and it DROPS
  post-start rows rather than quarantining them.
- `q4_late.out` (23:04:33Z): 0 non-quarantined rows with `predicted_at >= settled_at` outside crypto. That is a weak
  negative, since `settled_at` lags close.
- `q5_weather_late.out` (23:04:54Z): **1,025 weather `directional` + 268 `weather_baseline` non-quarantined rows were
  written after 10:00 PACIFIC on the target day**, which is past the 10:00-local cutoff in every CONUS zone.
- Crypto (q3): 80,616 non-quarantined rows at or after the ticker expiry.

So a scoring consumer (PR-3) scores iff `prob_convention = 'p_yes' AND NOT quarantined AND predicted_at < <the
domain's ex-ante cutoff>`. The cutoffs:

| domain | cutoff |
|---|---|
| sports | game start, already enforced at write |
| weather | 10:00 local on the target day |
| crypto | the ticker expiry |
| economics | none defined, so not scoreable |

**tau's ruling:** the cutoff helper lands in PR-3, not PR-1. It must not become a second implementation of weather's
cutoff. Either it owns the logic and `weather_fitness.forecast_cutoff_utc` imports it, or a test pins
helper == `weather_fitness.forecast_cutoff_utc` over several cities and dates, DST included. The fitness already
drops `predicted_at >= 10:00-local` (`weather_fitness.py:307-311`).

## 3. The writer (the single INSERT, `AlphaEventLedger._record_prediction`)

`_resolve_prob_convention(meta)` maps a declaration to `(prob_convention, prob_convention_basis)`.

| declaration | recorded label | counted as a refusal? |
|---|---|---|
| none | `('unknown', None)` | no: the normal fail-closed case |
| `'unknown'`, **even with a basis** | `('unknown', None)`: the basis is dropped | no |
| a value outside the vocabulary (including a non-`str`, `'P_YES'`, `'p_side'`) | `unknown` | yes |
| a non-default value whose basis is not in `KNOWN_BASES`, or is registered for a DIFFERENT label (#2330 round 1) | `unknown` | yes. This covers blank or non-`str` bases, untraced attestation names, and a basis vouching for another label. The DB CHECK would otherwise refuse a blank basis and lose the row. |
| `'p_yes'` without `forecast_prob` | `unknown` | yes. The ledger would have recorded `model_prob`, the traded-side confidence, which the label would misdescribe. |
| a well-formed declaration | the declaration and its basis | no |

- A refusal increments `PROB_CONVENTION_REFUSALS` and logs a WARNING once per (model_id, reason), like the side='no'
  tripwire beside it.
- **`predicted_prob` keeps exactly today's value** (forecast_prob if stamped, else model_prob). PR-1 changes LABELS
  ONLY (tau's ruling (a)), the validator channel included.

## 4. Producers: declare `p_yes` only where the table proves it at HEAD

The declaration is `sibyl.learning.prob_convention.declare(metadata, convention, basis)`. A domain model attests by
setting `yes_prob_attested_by` in its `predict_full()` output to the NAME of the traced path; the stripped name
becomes the basis `writer:directional/<name>`. Only a non-blank `str` counts: `True` and `1` are refused, because an
attestation that cannot say which path it came from cannot become a basis.

**The registry** (`KNOWN_ATTESTATIONS`, `KNOWN_BASES` in `prob_convention.py`, #2330 round 1) is what makes a name a
label.
- Only `weather.partition_cell_mass` and `nfl.moneyline_ticker_team` are known attestations.
- `KNOWN_BASES` maps each of the four writer bases to the ONE label it may carry.
- An unknown name, or a basis vouching for another label, is refused at the writer: `unknown`, plus
  `PROB_CONVENTION_REFUSALS` and a WARNING. It is refused loudly there, never dropped silently at the producer.
- The producers import their basis strings from the registry, so a producer and the registry cannot drift.
- No writer basis carries `not_p_yes`; that label is historic-backfill only.

| producer | declaration |
|---|---|
| `weather/model.py` `predict_full` | attests `weather.partition_cell_mass` on the ONE return that is the mass of a venue-placed cell. NOT the threshold geometry: its docstring says the caller asserts the event and the model cannot check it. NOT unplaceable cells, precipitation, snow or wind. |
| `nfl/model.py` `predict_full` | attests `nfl.moneyline_ticker_team` for `moneyline` only (`is_home` mapping; an unknown side is refused earlier). NOT spread, total, `win` or futures. |
| `trading/directional.py` | at the entry `forecast_prob` stamp: `p_yes` with basis `writer:directional/<attestation>` iff the prediction attests. **Exits: nothing** (they carry no `forecast_prob`; ruling (a)). |
| `domains/weather/baseline_observations.py` | takes an optional `prob_convention_basis` and declares nothing without it (it is a pure function over injected lookups). **The caller** `LiveTrader._record_weather_baseline_observations` passes `writer:weather_baseline/cell_memo`, because its `_probability_for` reads `_cell_memo`, which the model writes only after computing a placed cell's mass. This cohort never passes through `predict_full`'s output, so the model's attestation cannot reach it. |
| `execution/equities_slate_ledger.py` | `not_probability`, basis `writer:equities_slate/rank_only_nan` |
| crypto full ladder, `shadow_forecaster` | nothing. The partition is P(YES) per venue ticker, but a tte<=0 partition is the flat 0.5 sentinel, and `latest_partition` does not expose tte to the writer. Crypto has written no row since 2026-08-29T12:40Z, so that plumbing waits until crypto writes again (tau). |
| economics, MLB, NHL, `cohort_runner` | nothing. Economics never loaded its experts (`@production` is unresolved); MLB prices away tickers in the home frame (#2315). |

## 5. Historic rows: PR-2

`q3_classify.sql` (q2 is SUPERSEDED) is the adjudicated rule set. It becomes an operator-run backfill:

- a classifier unit-tested against this table, which prints the q3 counts on `--dry-run`;
- `--apply` updates only rows still `unknown`, in batches, stamping `backfill:<rule>@<sha>`.

No rule reads `predicted_prob`. **tau's must-have:** PR-2 labels the 724 `weather_baseline` rows at or after
2026-09-20T16:28:15Z (== `WEATHER_FITNESS_EPOCH_UTC`, derived independently) `p_yes` with basis
`backfill:weather_cell_geometry_207ccb271_running@<sha>`. tau switches `weather_fitness` to key on the column only
after PR-2 lands.

### §5 as built (PR-2)

The tool is `scripts/backfill_prob_convention.py`.

- **The rules** are q3's CASE rows, in q3's first-match order. A unit test drift-locks them to
  `q3_classify.sql` both ways: names, labels and ORDER. It also locks each rule's OWN time bounds (comparator and
  literal): q3's bounds for that rule, plus the analysed-period end declared for it in
  `tests/fixtures/prob_convention/analysed_period_ends.json`. Each rule is bounded by the period its
  code-history proof covers.
- **Open-ended rules end at `PROOF_HORIZON`**, which is set at deploy time to migration 071's deploy
  restart. Until then it is `None` and `--apply` refuses, so no run can guess it. The dry-run reports
  against `PROVEN_THROUGH`, the code-history proof as of writing. This is by design: the horizon arrives as a
  COMMITTED follow-up, so the operator's checkout stays clean and the stamped sha carries it.
  - **pconv PR-2b** (drafted as `DRAFT_pr2b_proof_horizon.md` in the lane handoff) sets `PROOF_HORIZON` to the floor-to-second
    of the EARLIEST of:
    1. the min mtime of the `src/` files the 071-carrying pull changed. A running daemon can lazily import new code from
       that instant;
    2. that pull's reflog time;
    3. every ledger-writer unit's `ExecMainStartTimestamp`.
  - These are captured read-only on gmk by the deploy runbook's q10 step, into `q10_proof_horizon.out`. A PR-2b test
    re-derives the constant from that file.
- **`--apply`** labels in ordered batches. A batch reports how many rows it picked and which it updated, and
  the loop ends only on an empty pick. A batch that the `unknown` recheck emptied (a concurrent writer) is
  not the end of the window.
- **`--revert-basis 'backfill:<rule>@<sha>'`** resets exactly that rule's rows to `('unknown', NULL)`: a
  dry-run count by default, a write with `--apply`. It refuses any basis that is not `backfill:`, before
  touching the database.
- **Basis vocabulary.** `backfill:<rule>@<sha>` is written and reverted ONLY by this tool, and is deliberately NOT in `KNOWN_BASES`.
  `--revert-basis` accepts exactly the bases `--apply` can write (a full match on a labelling rule's name and a 7-40 hex
  sha), and `--apply` refuses any sha that would stamp an unrevertable basis. That registry validates
  WRITER declarations on the INSERT path (`_record_prediction`), and 071's CHECK needs only a non-blank basis.
  PR-3 consumers filter on `prob_convention`, never on basis membership.
- **The test oracle is the measurement, not the tool.** The fixture rows are real gmk identity rows whose
  expected label comes from q3's CASE embedded verbatim (`q8_backfill_fixture_sample.sql`). The period-edge
  rows are CONSTRUCTED, and their expected labels come from running q3's CASE verbatim in PG, narrowed to
  `unknown` past a rule's declared analysed-period end.

## 6. Consumers: PR-3, after PR-2

The ledger-direct scoring consumers in pconv's lane:
- `monitoring/scoreboard.py` (the binary, scalar and CRPS selects);
- `monitoring/scoreboard_pairs.py` (binary + crypto);
- `monitoring/scoreboard_market.py`;
- `scripts/check_mlb_live_secondary.py`.

They filter on convention + quarantine + the ex-ante cutoff, and report what they refused. An event with any
non-scoreable leg is refused whole. The pre-registered RSI instruments (`scripts/rsi_*`) are frozen and left alone.

## After PR-1: the exit stamp (tau's ruling (a))

A separate PR, with a measured blast radius:
- side=no exits per domain in the validator channel over the last 30 days;
- which tournament scorers read them (weather no longer does);
- the recorded change point (sha and time) so windows can be epoched.

That PR stamps `forecast_prob = prediction.probability` on exits and fixes `compute_yes_prob`'s side=no
mis-conversion.

## Deploy (the operator deploys; flagged in PR-1)

- `restart_stale_daemons.sh:93` refuses to auto-restart when `migrations/` changed, and `deploy-local.sh` runs
  `alembic upgrade heads` before restarting.
- **The loss window, exactly.** Any ledger writer that imports post-071 code BEFORE 071 is applied loses its
  INSERTs: `UndefinedColumn`, then fail-soft `None` and a WARNING. The row is lost, the process is not. The writers:
  - the weather, nfl, economics, mlb, nhl and crypto trader daemons, if they restart in the window (`Restart=always`,
    or an operator restart);
  - `sibyl-festina-run` if its Tuesday timer fires in the window.

  Demonstrated on the dev DB: the pre-existing real-PG ledger tests fail with `UndefinedColumn: prob_convention`
  against `sibyl_gmk` at 069. **Procedure: run `deploy-local.sh` immediately after the pull.**
- **Downgrade has the same hazard in reverse.** Post-071 code still running after `downgrade 070` names dropped
  columns in every INSERT and loses every row. Stop or revert the writers first.
- The residual window is a TIMER-driven writer, or a daemon that restarts on its own, between the pull and
  `deploy-local.sh`. The weekly equities slate (`sibyl-festina-run`, Tuesdays) is the one TIMER-driven ledger INSERT
  writer. The other timer units that launch `sibyl run` (`sibyl-paper-equities-*`, `sibyl-paper-futures`) are
  equities/futures books, and `_record_alpha_prediction` never records outside `_LEDGER_DOMAINS` (`live_trader.py:188`).
- Mitigation: run `deploy-local.sh` promptly. Code that tolerates a missing column is not an acceptable mitigation.

## Evidence kept outside the repo

The raw agent outputs are in `/Users/dro/rice/sibyl/.claude/handoff/2026-09-24/pconv/`:
- `trace_verify_raw.json`: 5 tracers + 5 adversarial verifiers + the consumer inventory;
- `refute_crypto_directional_raw.json`;
- the red run `red_run_on_9fb96f1d6.txt`.
