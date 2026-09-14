# Strict R Backtest Reliability Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** Add a data-explicit, next-open share replay with nonduplicating daily evidence and migrate two R references without granting promotion authority.

**Architecture:** Versioned local dataset/protocol inputs feed a pure validated data layer, Decimal share ledger, real R target generator and atomic paired-evidence ledger. A new offline CLI uses this path; the old tournament remains exploratory and cannot promote R output.

**Tech Stack:** Python 3.13, stdlib Decimal/dataclasses/fcntl/json, existing pandas/parquet/numpy, R base + jsonlite. No new vendor integration or calendar dependency.

**Spec:** `docs/superpowers/specs/2026-09-14-rstrat-strict-reliability-design.md`

## Global Constraints

- Research-only; no registry, production data, deployment, purchase or capital-routing action.
- New PR stays a DRAFT, stacked on #2206; raold is the only author/committer, no co-author/AI trailers.
- Money is Decimal cents; share quantities Decimal; floats only for fractional returns/statistics.
- Information through close D → next canonical session open fill → daily close NAV.
- Missing required fills/marks or provenance fail; no fabricated membership, sessions, marks or terminal values.
- Data source declarations are not vendor verification. Accounting validation never implies investment/promotion evidence.
- Use apply_patch. Preserve others' work. Workers own only their named files and do not spawn agents.
- Use the existing venv explicitly with `PYTHONPATH=<worktree>/src /Users/dro/rice/sibyl/.venv/bin/python`; do not resync it.

## Interfaces

Data module exports frozen dataclasses:

```python
MarketSession(day: date, open_at: datetime, close_at: datetime)
PriceBar(open_cents: Decimal | None, high_cents: Decimal | None,
         low_cents: Decimal | None, close_cents: Decimal | None,
         volume: Decimal | None)
Membership(security_id: str, ticker: str, effective_from: date,
           effective_to: date | None, known_from: date,
           effective_to_known_from: date | None = None)
CorporateAction(security_id: str, day: date, kind: str, known_from: date,
                ratio: Decimal | None = None, amount_cents: Decimal | None = None,
                payment_date: date | None = None)
StrictDataset(universe_id: str, sessions: tuple[MarketSession, ...],
              prices: dict[str, dict[date, PriceBar]],
              membership: tuple[Membership, ...],
              actions: tuple[CorporateAction, ...], manifest_hash: str,
              coverage_start: date, coverage_end: date,
              provenance: dict[str, object])
```

`StrictDataset.members_on(day, *, known_on=None) -> frozenset[str]` uses half-open
membership with separate entry/exit knowledge dates;
`load_dataset(manifest_path) -> StrictDataset` checks
files/hashes/schemas. `BacktestValidationError(ValueError)` is the shared error.

Accounting exports `CostSpec`, `TargetDecision(day, weights)` and `ReplayResult`;
`replay_target_book(dataset, decisions, *, start, end, capital_base_cents,
book, max_gross, costs) -> ReplayResult`. Decisions use stable security IDs and
Decimal weights. `ReplayResult.rows` is a list of JSON-compatible dictionaries
with `date`, `gross_return`, `net_return`, `nav_cents`, `cash_cents`,
`receivables_cents`, `transaction_cost_cents`, `borrow_cost_cents`,
`financing_cost_cents`, `trades`, `holdings`, `decision`, `status`.
`ReplayResult.pending_decisions` and `ending_holdings` preserve unexecuted/end state.
Money/quantities in JSON are Decimal strings. Empty start book is cash.
For R numeric output, use the typed
`TargetDecision.from_r_floats(day, weights: Mapping[str, float])` factory.
The normal constructor requires Decimal weights without tolerance; the factory
stores Decimal weights and preserves the documented float-origin aggregate
tolerance. Do not mix exact Decimal and float inputs.

Evidence exports `experiment_id(definition) -> str`,
`append_evidence(root, *, definition, run, rows) -> dict`, and
`paired_summary(rows, *, block_length, seed) -> dict`. Rows contain `date`,
`strategy` (full replay row), `benchmark` (full replay row); both dates match.
Run requires `as_of`, `dataset_hash`, `output_hash`; exact retry is a no-op.

Runner exports `run_strict_backtest(*, dataset_manifest, protocol_path, as_of,
out_dir, rscript="Rscript") -> dict`. Protocol schema: version 1, strategy
(`reference_xsec_reversal` or `reference_equal_weight`), `evaluation_start`,
`seed`, `min_names`, `capital_base_cents`, `book`, `max_gross`,
`costs` (CostSpec fields), `block_length`. Control is `weight_permutation`.
Reports have `promotion_eligible=False` unconditionally.

### Task 1: Validated dataset boundary

**Files:** Create `src/sibyl/research/r_backtest/__init__.py`, `data.py`, and
`tests/unit/research/test_r_backtest_data.py`.
**Consumes:** local manifest/files described in the spec.
**Produces:** all data dataclasses, `load_dataset`, shared validation exception.

- [x] Write fixture builders in the test file using real tiny parquet files,
  JSONL and SHA256 descriptors. First test loads a valid raw-price manifest;
  changing a file after hashing must raise `BacktestValidationError`.

```python
def test_changed_price_bytes_are_rejected(tmp_path):
    manifest = make_dataset(tmp_path)
    mutate_price_file(tmp_path / "prices/A.parquet")
    with pytest.raises(BacktestValidationError, match="hash"):
        load_dataset(manifest)
```

- [x] Run `python -m pytest tests/unit/research/test_r_backtest_data.py -q -o addopts=`;
  record RED for the missing boundary, then implement it.
- [x] Validate the exact schema above, dates/timestamps, finite numerics, source
  fields, hash integrity, complete calendar/action coverage, membership overlap
  and security IDs. Missing price cells stay None. Reject duplicate keys/rows,
  ambiguous same-day actions and timezone/calendar-label corruption.
- [x] Add literal behavioral cases: known holiday adjacency is allowed; a price
  date absent from the supplied session calendar fails; a supplied calendar's
  declared bounds cannot be used outside coverage; future-known membership is
  invisible; member exits exactly at effective_to; stale ticker reuse cannot
  alias securities; unused security's missing bar remains representable;
  negative/nonfinite prices and action ratios fail.
- [x] A late-learned exit must not leak into earlier knowledge snapshots or
  erase valid pre-exit history; reject ambiguous as-known ticker reuse.
- [x] Run focused tests, Ruff and mypy; commit only owned files, write TDD report.

### Task 2: Self-financing share-and-cash replay

**Files:** Create `src/sibyl/research/r_backtest/accounting.py` and
`tests/unit/research/test_r_backtest_accounting.py`.
**Consumes:** Task 1 data objects / validation exception.
**Produces:** CostSpec, TargetDecision, ReplayResult, replay_target_book.

- [x] Write hand-derived tests first. A 100000-cent all-cash account entering
  one flat-price stock at 10 per-side bps finishes at `100000 / 1.001` cents
  (self-financing cost), rather than borrowing its own fee.

```python
def test_entry_is_self_financing(flat_dataset):
    result = replay_target_book(flat_dataset, entry_at_prior_close(),
        start=D1, end=D1, capital_base_cents=100000,
        book="long_only", max_gross=1, costs=costs(per_side_bps=10))
    assert Decimal(result.rows[0]["nav_cents"]) == pytest.approx(Decimal(100000) / Decimal("1.001"))
    assert Decimal(result.rows[0]["cash_cents"]) >= 0
```

- [x] Run the focused file to record RED. Implement a locally scoped Decimal
  context, strict decisions, next-session mapping and a cash/share/receivable
  state machine. Build one complete row per requested session.
- [x] Compute pretrade marked NAV and solve `V+rate*sum(abs(w*V-old))=preNAV`
  by bounded bisection. Charge actual notional exactly once. Validate neutral
  sum near zero and gross<=cap, or long-only nonnegative weights with sum<=1.
  Use a documented tolerance only for fractional weight floating conversion;
  money remains Decimal and conservation is checked.
- [x] Enforce lagged complete ADV/participation; no today-volume look-ahead.
  Accrue ACT/365F borrow/debit costs on close→open and open→close with prior
  endpoint exposure. Apply split/dividend/terminal events and receivable payments
  as the spec states. Nonpositive NAV or missing required marks fail.
- [x] Add tests for known overnight/intraday moves, unchanged 50/50 targets
  after 10%/0% price drift, no-row hold, explicit flat, last-day exit, pending
  last-close target, missing held/non-held prices, no realized-day reallocation,
  split neutrality, dividend receivable versus cash date, short dividend,
  sourced terminal value, capacity using only pre-decision volume, weekend
  financing, negative/boolean/nonfinite cost inputs and NAV exhaustion.
- [x] Run focused tests, Ruff/mypy; commit owned files and write TDD report.

### Task 3: Nonduplicating paired evidence ledger

**Files:** Create `src/sibyl/research/r_backtest/evidence.py` and
`tests/unit/research/test_r_backtest_evidence.py`.
**Consumes:** JSON-compatible complete paired replay rows.
**Produces:** experiment_id, append_evidence, paired_summary.

- [x] Write tests of actual temporary files, not mocked storage. First append
  creates n observations; exact retry leaves ledger bytes identical; a later
  as-of adds only a new suffix. A changed old monetary/status/return row rejects
  without changing the ledger.

```python
def test_retry_does_not_add_evidence(tmp_path):
    first = append_evidence(tmp_path, definition=definition(), run=run(), rows=rows())
    before = Path(first["ledger_path"]).read_bytes()
    second = append_evidence(tmp_path, definition=definition(), run=run(), rows=rows())
    assert second["n_observations"] == first["n_observations"]
    assert Path(first["ledger_path"]).read_bytes() == before
```

- [x] Record RED, then implement canonical strict JSON hashing, full row
  validation, per-experiment file locking and atomic single-ledger publication.
  Stable identity excludes data/as-of; run identity includes them. Hash the
  complete source/config definition. Never erase a rejected run's prior evidence.
- [x] Test missing/inserted/reordered/changed prefixes, concurrent identical
  writers, distinct code/config/control creating a distinct experiment, and
  data extension not doing so. Reject nonfinite/boolean return fields and mismatched
  strategy/control dates; preserve exact monetary strings.
- [x] Reuse the existing circular block-bootstrap primitive after strict
  validation. Summarize same-date net excess only, with sample counts and
  insufficient-sample status below max(30, 2*block_length). Deterministic seed;
  constant equal-control excess gives zero interval. Report descriptive only,
  promotion_eligible=False, and distinct local experiment trial counts explicitly
  as a lower bound, not a census of all past human attempts.
- [x] Run focused tests, Ruff/mypy; commit owned files and write TDD report.

### Task 4: Real R references, offline CLI and legacy containment

**Files:** Create `r_strategies/strict/reference_strategies.R`,
`src/sibyl/research/r_backtest/runner.py`, `scripts/run_r_backtest.py`,
`tests/unit/research/test_r_backtest_runner.py`,
`tests/unit/scripts/test_run_r_backtest.py`; modify
`scripts/run_r_strategies.py`, `src/sibyl/research/r_strategy_runner.py`,
`src/sibyl/research/rstrat_roster.py`, the R-domain-only guard in
`src/sibyl/research/tournament.py`, related runner/roster/promotion tests,
`r_strategies/README.md`, `CONTRACT.md`, `src/sibyl/research/README.md`, and create
`src/sibyl/research/r_backtest/README.md`.
Relevant documentation-sync files: `scripts/README.md`,
`docs/MODULE_NOTES.md`, `docs/KEY_CLASSES.md`, `docs/SESSION_LOG.md`;
generated `docs/MODULE_MAP.md` and Stats anchors in `CLAUDE.md` / `README.md`.
Integration corrections also touch `r_backtest/data.py`, `accounting.py`,
and their two existing test files.
**Consumes:** Tasks 1–3 exact interfaces.
**Produces:** end-to-end strict runner, CLI, references, legacy no-promotion gate,
documentation and testable usage contract.

- [x] Regress and fix dependency gaps found during integration preflight:
  nonzero fills on/after terminal events; use of later-known required action
  terms; cash-only replay escaping declared coverage; rejected unambiguous
  same-day split/cashflow combinations. Require integer schema version 1 at
  both loader and replay provenance boundaries. Keep public interfaces unchanged.
- [x] First write a real-R end-to-end synthetic test. Two otherwise identical
  datasets with changed future rows produce identical past decisions/ledger
  prefix; same-asof retry adds no observations. Missing membership must reject
  before R scoring. Equal-weight versus permuted control has zero paired excess.
  Skip real-R tests only if Rscript/jsonlite genuinely absent.
- [x] Record RED. Build causal decision panels from dataset sessions/membership
  and adjacent split/dividend-aware returns. No observed-date intersection may
  replace the canonical calendar. Require declared min_names and warm-up before
  evaluation; insufficient post-start coverage fails rather than flat/omitted.
- [x] R writes strategy/control targets with full numeric precision. Day-keyed
  fixed-seed permutation never depends on run as-of; empty degenerate reversal
  emits explicit cash. Python validates every expected decision date and book.
- [x] Run strategy and control through the SAME replay, record full data/runtime/
  code/protocol hashes, and append paired rows through Task 3. Use fresh temp
  paths; publish completed report only after successful validation/evidence write.
  Protocol/IO/R failures leave prior successful evidence/report intact and exit
  nonzero with a concise reason. No DB dependency or provider network calls.
- [x] Test the ledger/report commit boundary separately: after a successful
  ledger commit, report-publication failure preserves accepted evidence and the
  old report, raises an explicit post-commit error, and an exact retry rebuilds
  the view without duplicating observations. Pre-commit failures do not change
  existing ledger bytes.
- [x] CLI: required `--dataset-manifest`, `--protocol`, `--as-of`, `--out-dir`;
  optional `--rscript`. Printing report JSON must not print raw environment.
- [x] At `_maybe_auto_promote`, refuse all legacy rstrat evidence unconditionally,
  even when requested. Keep its public call shape for compatibility. Default
  legacy auto_promote=False and label legacy round notes / leaderboard metadata
  exploratory, without altering generic tournament mathematics or existing state.
- [x] Refuse the rstrat domain in the generic automatic-promotion API too;
  test direct Python invocation with an otherwise gate-passing R board and
  unchanged registry. Non-R mathematics and explicit operator commands remain
  unchanged.
- [x] Harden legacy RosterRow/apply_cost_model rates against negative, bool,
  nonfinite and absurd values (cost<=10000bps, assumed turnover in [0, 100]);
  invoke validation even for zero-cost branches. Preserve valid legacy arithmetic
  as exploratory. Correct long-only roster metadata for RMT, copula-HRP and IBS.
- [x] Test actual CLI entrypoint, exactly-once cost debit, failure preservation,
  promotion requested-but-refused, legacy discovery unchanged, expected reference
  status/cash behavior, future invariance, record identity and pending trades.
  Final-review follow-up completed: future/extension assertions cover reversal
  and equal-weight full paired rows and both books' decisions. Bounded events
  force the older request to publish after the newer request; accepted horizon,
  provenance, both end states (receivables/pending targets), summary and ledger
  remain newer. Focused reference/race selection: 16 passed (including the
  session offset/DST regressions). Publication locking needed no code change.
- [x] Document exact JSON manifest/protocol examples, synthetic versus authentic
  data, raw+cashflow convention, explicit daily financing/slippage assumptions,
  historical descriptive scope, missing-data remediation and all open limits.
- [x] Run the focused changed-area suite, Ruff/mypy, all R parse and roster/doc
  sync checks. Commit scoped files and write the implementation report.

## Controller verification and draft handoff

After task review, the controller owns the final whole-branch independent and
panel reviews, broader research/scripts suite and full `just pre-push` run.
Record exact verification output and explicitly disclose reproducible baseline
failures. This split avoids duplicating broad runs during task implementation.
Publish a separate draft PR, verify its remote SHA and raold-only authorship,
and verify both PRs remain unmerged with automatic merging disabled. The PR
body carries final verification results; publication does not authorize a merge.
