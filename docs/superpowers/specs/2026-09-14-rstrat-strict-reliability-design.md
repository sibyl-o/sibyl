# Strict R backtest reliability — first migration

Date: 2026-09-14. User approved the strict shared-engine approach, reference-first
migration and exploratory-only treatment of legacy/incomplete-data runs.
Stacked on draft PR #2206 (`fa9800970`); neither PR authorizes a merge or deploy.

## Outcome and boundary

Build an offline, shared portfolio replay and evidence path. R generates target
decisions; Python owns executable timing, shares/cash, costs and measurement.
Migrate the package-free cross-sectional reversal and equal-weight references.
Leave the other R strategies available as explicitly exploratory legacy runs.
No R result in this PR can auto-promote, including a successful strict replay.

This is not a new trading system, a vendor ingestion project or proof of edge.
Do not modify historical artifacts, production data, registries or deployment.
No purchases or authenticated data requests. All commits/PR attribution: raold
only, without co-author or AI-attribution trailers.

## Data honesty

The inspected local cache contains only OHLCV price files. Authentic historical
membership, delistings and corporate-action files are absent; price provenance
does not survive in their parquet metadata. The existing NYSE calendar covers
2024–2027 only, shorter than the cache. Do not infer membership or exchange
sessions from price-file names, first/last bars or ordinary business weekdays.

Require a versioned JSON dataset manifest referencing content-hashed local files:

- `schema_version: 1`, nonempty `universe_id`, `provider`, `price_basis: "raw"`,
  `generated_at` (timezone-aware ISO timestamp).
- `sessions`: descriptor `{path, sha256, source, coverage_start, coverage_end}`.
  JSONL rows: `{date, open_at, close_at}`. Dates are ISO session labels;
  timestamps are timezone-aware. Rows are strictly ordered, unique, nonoverlapping,
  open before close, and within declared coverage. Refuse requests outside it.
  This first strict US-stock path uses `Basis.NYSE_SESSION`: both instants must
  lie in `day_bounds(date, Basis.NYSE_SESSION)`'s half-open civil-day interval.
  Equivalent timestamp offsets are interchangeable. Supplied rows define actual
  sessions, holidays and early closes; no fixed exchange hours are inferred.
  Overnight markets with a different trade-date rule are unsupported.
- `membership`: descriptor `{path, sha256, source}`. JSONL rows:
  `{security_id, ticker, effective_from, effective_to, known_from,
  effective_to_known_from}`.
  Intervals are half-open; `effective_to` may be null. Reject overlaps for a
  security and overlapping reuse of a ticker by different securities. Entry
  becomes visible only when `known_from <= decision_date`; an exit applies to
  an as-known query only when `effective_to_known_from <= decision_date` too.
  Exit knowledge is required for closed intervals and null for open intervals;
  it may follow the effective exit date (late discovery). Reject ambiguous
  as-known ticker/security collisions rather than picking one row. Knowledge
  dates mean the first decision-session close where a fact can be used, not an
  unqualified publication date: a source adapter with only a publication date
  must conservatively delay usability until the next canonical session.
  Within supplied calendar coverage, knowledge labels must be sessions; earlier
  knowledge remains a source declaration. Stable security IDs, not ticker
  strings, are the target-book keys. Replay separately checks actual effective
  membership at execution; a late-learned exit cannot silently authorize an
  out-of-universe entry or retrospectively reallocate its weight.
- `corporate_actions`: descriptor `{path, sha256, source, complete_from,
  complete_through}`. An empty file is allowed only with explicit complete
  coverage. Rows contain `{security_id, date, kind, known_from}` plus
  `ratio` for `split`, or `amount_cents` and `payment_date` for `dividend` /
  `terminal`. Ratio must be positive; amount nonnegative; payment not before
  entitlement. Source-known dates later than the event cannot establish a mark
  at the earlier event. Duplicate/ambiguous events fail.
- `prices`: mapping security ID to `{path, sha256}` parquet descriptor.
  Columns: `date, open, high, low, close, volume`, with prices in dollars at the
  file boundary. Convert to Decimal cents immediately. Dates are session labels,
  never converted from midnight UTC into the prior New York day. Prices must be
  positive where present; missing values remain missing, never forward-filled.
  Require OHLC consistency for complete bars and nonnegative volume.

All descriptor hashes are checked before use. Unknown IDs and duplicate rows
fail. Missing bars for unused securities need not invalidate a run. Required
fills/marks do. A supplied source declaration is provenance, not independent
proof of vendor completeness; reports must preserve that distinction.

## Clock and share ledger

Use one explicit clock: information through session D's close → target decision
dated D → execution at the next canonical session's open → daily NAV at close.
Previous shares receive the overnight move; new shares receive the intraday move.
No contemporaneous close fills and no shifting a missed fill to a later session.

- A target mapping means rebalance; `{}` means close everything; no decision row
  means hold the same shares. Neither absent nor failed signal means cash.
- At a fill, every nonzero target must be a member at the decision date and at
  execution. Existing holdings are never deleted merely because membership ends.
  Exiting a departed security is allowed when its price is available.
- Both reference strategies emit a decision for every eligible evaluation day.
  Insufficient feature coverage after declared warm-up is a failure. A genuinely
  degenerate reversal signal emits an explicit flat target.
- The locked evaluation start is the first measured session. References also
  generate the preceding canonical close's decision for that session's opening
  fill, requiring feature/ADV warm-up before that decision. Do not advance the
  measurement start when that history is missing.
- Use Decimal cents for cash, prices, NAV, fees and receivables; Decimal share
  quantities. Floats are allowed for fractional returns and statistical output,
  not money. Replay and causal feature arithmetic use a fresh explicit Decimal
  context: precision 50, ROUND_HALF_EVEN, Emin=-999999, Emax=999999, capitals=1,
  clamp=0, initially clear flags and InvalidOperation/DivisionByZero/Overflow
  traps. Caller and mutable DefaultContext settings cannot affect results or
  identity; caller settings/flags are preserved, including on errors. Typed R
  weight tolerance comparisons use exact `copy_abs()` outside replay.
- Splits change shares before the session opens. Dividends establish receivables
  from prior holders on the entitlement date, including liabilities on shorts;
  cash moves at the first session on/after the supplied payment date. Terminal
  events remove shares for an explicitly sourced cash/receivable amount, never
  an inferred zero or last-price liquidation. Apply splits before same-day cash
  entitlements (amount is per post-split share).
- Any required open/close mark missing or nonpositive invalidates the run. A
  terminal action may resolve an otherwise unpriced holding. No missing-name
  redistribution, omitted reopening loss or zero-return substitution.
- No forced final liquidation. An executable explicit exit pays its cost even
  on the last evaluation day. A decision at the final close is pending, recorded
  as such, and is not counted as an executed trade.
- Nonpositive NAV fails loudly. Reports include ending holdings, receivables,
  pending decisions and the marked-not-liquidated end convention.

## Costs and capacity

Protocol requires `capital_base_cents` (positive integer), `book` (`neutral` or
`long_only`), `max_gross` (positive, at most 3), `per_side_bps`, `slippage_bps`,
`annual_borrow_bps`, `annual_financing_bps`, `max_participation` and
`adv_lookback` (positive integer).

Reject booleans, nonnumeric/nonfinite values, negative rates, transaction/slippage
rates over 1000 bps each, annual rates over 10000 bps, and participation outside
(0, 1]. Total transaction rate times max_gross must be less than 1. These are
input sanity limits, not recommendations or calibrated broker prices.

Cost = sum of absolute actual traded notionals ×
`(per_side_bps + slippage_bps)/10000`, debited once. Targets are fractions of
post-transaction-cost NAV. Solve the scalar self-financing equation
`V_post + cost(target * V_post - current_values) = V_pre`; this prevents a
fully invested long-only entry from borrowing its own commission.

Unchanged target percentages can require trades after market drift. No decision
means no rebalance cost. Borrow charges apply to short market value; financing
to negative cash. Use ACT/365F elapsed time and left-endpoint notionals separately
for close→open and open→close. This is an explicit daily financing approximation;
cash settled on a non-session payment date is credited next session. No cash
interest credit, taxes or borrow rebates are modeled.

Capacity uses the required trailing `adv_lookback` canonical sessions' raw
dollar volume available by the decision close. Every traded notional must be
at most `max_participation * ADV`; missing coverage fails that trade, not a
favorable partial average. Apply this to exits too. Static bps/participation are
declared simulation assumptions, not guaranteed fills or located stock borrow.

For each session output net/gross fractional return, NAV/cash/receivables in
cents, target/hold status, actual trades, transaction/borrow/financing debits and
holdings. Gross daily return is the net return plus that day's explicit cost
debits divided by prior net NAV; it is not a separate frictionless portfolio.
Never run the legacy cost model over already-net replay output.

## References and matched control

A new R script under `r_strategies/strict/` is outside legacy root discovery.
It reads a runner-prepared JSON decision panel with dated eligible IDs and
historical one-session total returns (split/dividend-aware), and writes dated
target decisions for `reference_xsec_reversal` or `reference_equal_weight`.
Reversal uses negative demeaned prior/current-known return, gross normalized;
equal-weight uses the same eligible cross-section. Enforce a fixed minimum
name count and explicit evaluation start, independent of observed profitability.
Nonfinite raw features, centered values, gross or emitted weights fail R
execution; only genuinely finite zero gross may emit an explicit cash target.

Reference eligibility starts from current as-known members and excludes a
departure effective by the next execution session only if that departure was
already known at this decision close. This permits planning an announced exit
without consulting later-learned membership. The next canonical calendar
session must be supplied even for the final pending target; future prices are
not required. Unknown-at-decision departures are not retrospectively filtered:
an infeasible fill still fails the replay. Missing required prices never prune
the eligible cross-section.

The control permutes the strategy's contemporaneously known weights across the
same eligible IDs using a fixed protocol seed keyed only by decision date, not
run as-of. It preserves that day's gross/net/concentration, uses the same
execution/cost engine, and changes the link to subsequent asset returns. It is
one preregistered exposure-matched diagnostic control, not a full randomization
test or a guarantee of factor matching. Equal-weight and its permuted control
must coincide: a useful zero-excess end-to-end check.

The runner prepares each feature using only data/events known by that decision
close. Future-row perturbation and later-as-of prefix tests cover both real R
reference outputs. The share replay alone does not certify signal causality.

## Evidence, identity and containment

Create an R-only evidence ledger; do not modify generic domain tournament math.
Its observation is a paired daily net return, never a weekly cumulative PSR.

- Stable experiment identity hashes the canonical protocol, strategy/control,
  relevant R/Python implementation hashes and runtime versions. Do not include
  routine data-snapshot or as-of changes in this identity.
  This includes `civil.py` and a runtime SHA-256 of the selected New York TZif
  rules: first matching file in stdlib `zoneinfo.TZPATH`, otherwise the optional
  `tzdata.zoneinfo` resource. No absolute host paths enter identity. As with
  loaded source, timezone files/search configuration must remain unchanged
  during the process; restart after timezone updates. This is runtime provenance,
  not independent validation of supplied exchange-session coverage.
- Each run records the dataset manifest/content hash, as-of, output hash and
  parameters. Exact retries are idempotent. Later runs append only an unseen
  suffix; changed, missing or inserted old rows invalidate the run and preserve
  prior evidence. Compare old decisions/statuses/NAV/costs as well as returns.
- Use per-experiment file locking and a single atomic ledger replacement so
  concurrent retries cannot duplicate evidence. Never overwrite a prior ledger
  after validation, pre-commit I/O or prefix failure. Preserve exact monetary
  strings. The ledger is authoritative; a report is a derived view, not a second
  transaction participant. If report publication fails after a successful ledger
  commit, preserve the prior report and the committed evidence, exit nonzero
  with an explicit post-commit/report-publication error, and allow an idempotent
  retry to rebuild the report. Never roll back or duplicate accepted days.
- Evaluation begins at a locked common date, not first invested/profitable day.
  All requested evaluation sessions must be represented, including genuine cash.
- Report paired daily mean excess with a deterministic circular block-bootstrap
  descriptive confidence interval when enough observations exist (at least 30
  and at least twice the selected block length); otherwise report insufficient
  sample. Do not infer a promotion threshold or treat neighboring days as iid.
  Preserve the signed-integer protocol seed in identity/provenance. The reused
  bootstrap RNG receives `seed modulo 2**32`; report that derived seed as well.
  Distinct protocol seeds may share a bootstrap stream, never independent
  historical observations. Validate summary prerequisites before evidence
  commit and explicitly identify any remaining post-commit report-build failure.
- All output claims are `accounting_validated` / `descriptive`, with
  `promotion_eligible: false`. Historical runs do not become untouched data by
  being reexecuted. Future confirmatory gates require a separate locked protocol.
- Record distinct experiments as distinct trial identities. Never count an exact
  rerun or ordinary data extension as another trial. No completeness claim about
  unrecorded past human experiments; include that limitation in the report.
- Legacy weekly runner/scorer remain callable for exploration, clearly labeled,
  but `_maybe_auto_promote` must refuse all R legacy evidence even when a caller
  requests promotion. Enforce the same refusal at the `rstrat` domain boundary
  of the generic automatic-promotion API so a Python caller cannot bypass the
  wrapper. Leave non-R scoring/promotion mathematics and explicit operator
  promotion commands unchanged. Preserve old registry/state; no retroactive
  migration.

## Implementation layout and tests

Use `src/sibyl/research/r_backtest/{data,accounting,evidence,runner}.py` with a
small package README and `__init__.py`, `scripts/run_r_backtest.py`, and
`r_strategies/strict/reference_strategies.R`. Tests mirror these responsibilities
under `tests/unit/research/` and `tests/unit/scripts/`.

Test real production boundaries: small hand-calculated ledgers, real parquet
fixtures, real R reference decisions, same-run schema/hashes, holidays versus
missing sessions, corporate actions, drift turnover, exits, borrowing/financing,
cash/failed states, missing held prices, future invariance and evidence retries /
prefix corruption / concurrent writes. Retain legacy regression coverage. No
production-data refresh or whole-suite strategy performance claim.

Primary methodology references: [NYSE sessions](https://www.nyse.com/trade/hours-calendars),
[CRSP return and delisting definitions](https://www.crsp.org/crsp_pdf/crsp-us-stock-indexes-databases-data-descriptions-guide-crspaccess/),
and [backtest overfitting](https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf).
These inform the design; none certifies the local data or this implementation.
