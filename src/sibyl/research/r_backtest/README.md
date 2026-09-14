# Strict R reference backtests

Offline, research-only backtests in which R generates target weights and Python
owns the executable share-and-cash replay, validation, costs, and evidence.
Every report is descriptive, `accounting_validated`, and permanently
`promotion_eligible: false`.

## Components

| File | Purpose |
|------|---------|
| `data.py` | Verify a versioned, content-hashed local dataset manifest and load canonical sessions, as-known membership, raw OHLCV, and corporate actions without filling or inference. |
| `accounting.py` | Replay close-D targets at the next canonical open with Decimal cents/shares, corporate actions, capacity, transaction costs, and ACT/365F borrow/financing. |
| `evidence.py` | Maintain the locked, append-only paired-observation ledger and compute descriptive block-bootstrap summaries. |
| `runner.py` | Build causal panels, call real R under `Rscript --vanilla`, replay reference/control identically, and atomically publish a derived report. |

## Input contract

The manifest uses exact schema-version-1 fields. Paths are relative to the
manifest, and every descriptor's lowercase SHA-256 must match the referenced
bytes. The snippets below illustrate schemas, not a mutually runnable dataset:
the two-ID manifest excerpt must be expanded to at least `min_names`, and its
calendar/prices must include the protocol's complete feature and 20-session ADV
warm-up, evaluation horizon, and following pending-target session.

```json
{
  "schema_version": 1,
  "universe_id": "example-us-equities",
  "provider": "declared-example-source",
  "price_basis": "raw",
  "generated_at": "2026-09-14T12:00:00-04:00",
  "sessions": {
    "path": "sessions.jsonl",
    "sha256": "<64 lowercase hex characters>",
    "source": "declared-calendar-source",
    "coverage_start": "2026-03-02",
    "coverage_end": "2026-03-10"
  },
  "membership": {
    "path": "membership.jsonl",
    "sha256": "<64 lowercase hex characters>",
    "source": "declared-membership-source"
  },
  "corporate_actions": {
    "path": "corporate_actions.jsonl",
    "sha256": "<64 lowercase hex characters>",
    "source": "declared-actions-source",
    "complete_from": "2026-03-02",
    "complete_through": "2026-03-10"
  },
  "prices": {
    "perm-id-a": {"path": "perm-id-a.parquet", "sha256": "<64 lowercase hex characters>"},
    "perm-id-b": {"path": "perm-id-b.parquet", "sha256": "<64 lowercase hex characters>"}
  }
}
```

The JSONL rows are, respectively:

```json
{"date":"2026-03-02","open_at":"2026-03-02T09:30:00-05:00","close_at":"2026-03-02T16:00:00-05:00"}
{"security_id":"perm-id-a","ticker":"AAA","effective_from":"2026-03-02","effective_to":null,"known_from":"2026-03-02","effective_to_known_from":null}
{"security_id":"perm-id-a","date":"2026-03-05","kind":"split","known_from":"2026-03-05","ratio":2}
{"security_id":"perm-id-a","date":"2026-03-05","kind":"dividend","known_from":"2026-03-05","amount_cents":25,"payment_date":"2026-03-07"}
```

Each price parquet has exact columns `date, open, high, low, close, volume`.
Dates are canonical session labels; price columns are raw dollars and are
converted immediately to Decimal cents. A split and a cash entitlement may
share a day; duplicate same-kind events may not. Split is applied first, and
the cash amount is per post-split share. Empty corporate-actions JSONL is valid
only with explicit complete coverage.

Session labels use the US-stock `Basis.NYSE_SESSION` rule in `sibyl.civil`.
Each supplied open and close must fall in the label's half-open New York
civil-day interval from `day_bounds`; equivalent UTC or alternate-offset
timestamps are accepted identically. Supplied rows still define actual sessions,
holiday omissions and early closes, without inferred 09:30/16:00 hours. Overnight
markets with different trade-date rules are unsupported by this first path.

The exact protocol schema is:

```json
{
  "schema_version": 1,
  "strategy": "reference_xsec_reversal",
  "evaluation_start": "2026-03-04",
  "seed": 20260914,
  "min_names": 20,
  "capital_base_cents": 10000000,
  "book": "neutral",
  "max_gross": 1,
  "costs": {
    "per_side_bps": 5,
    "slippage_bps": 5,
    "annual_borrow_bps": 100,
    "annual_financing_bps": 500,
    "max_participation": 0.01,
    "adv_lookback": 20
  },
  "block_length": 5
}
```

Use `reference_equal_weight` with `book: "long_only"`; use
`reference_xsec_reversal` with `book: "neutral"`. `evaluation_start` is the
first measured session. The runner also needs the preceding close's feature and
ADV history for that session's opening fill, plus one following calendar
session for the final pending target. It never advances the locked start.

## Run and data flow

```text
hashed local manifest + protocol
  -> causal Python panel (canonical security-ID order)
  -> R target + date-keyed permutation control (`--vanilla`, pinned RNG kind)
  -> same Python replay for both books
  -> authoritative evidence.json
  -> derived report.json
```

Run from the repository root:

```bash
PYTHONPATH=src python scripts/run_r_backtest.py \
  --dataset-manifest /path/to/manifest.json \
  --protocol /path/to/protocol.json \
  --as-of 2026-03-09 \
  --out-dir /path/to/offline-output
```

There is no database, registry, provider-network, deployment, purchase, or
capital-routing action. The experiment ledger is the single commit point;
`report.json` is a recoverable view. An exact retry is idempotent, an extension
may append only an identical historical prefix, and historical retries cannot
replace the accepted latest horizon.

Outputs live under `OUT/experiments/<experiment_id>/`: `evidence.json` contains
the exact definition, complete paired daily observations, and run receipts;
`report.json` contains the accepted horizon/provenance and end states, requested
run receipt, descriptive summary, limitations, and `promotion_eligible: false`.
The definition hashes the protocol, R strategy/control, relevant replay,
evidence/bootstrap/atomic-write implementations, and Python/R/NumPy/PyArrow/
jsonlite/RNG versions. Dataset snapshot and `as_of` belong to each run, so an
ordinary extension does not manufacture a new experiment identity.
The definition also hashes `civil.py` and the selected New York TZif bytes
(first matching `zoneinfo.TZPATH` file, or the optional `tzdata.zoneinfo` resource
fallback), without storing host paths. Restart the process after timezone file
or search-path changes, as for implementation updates; this fingerprints runtime
rules and does not certify the supplied exchange calendar.

The original signed integer protocol `seed` remains identity- and
provenance-bearing. R derives its decision-date seed from that full decimal
integer. The NumPy bootstrap has a narrower seed domain, so the report also
records `bootstrap_seed = seed % 2**32`; this deterministic adapter does not
replace or truncate the original protocol seed.

## Conventions and limits

- Replay and causal features use a fresh Decimal context: precision 50,
  ROUND_HALF_EVEN, Emin=-999999, Emax=999999, capitals=1, clamp=0, clear initial
  flags and InvalidOperation/DivisionByZero/Overflow traps. Caller rounding,
  precision, traps, exponent limits and mutable DefaultContext cannot influence
  evidence. Caller settings and flags survive both success and failure. R-float
  target tolerance uses exact `copy_abs()` before entering replay.
- Nonfinite reference features or derived centered values, gross or weights
  fail R execution before evidence/report publication. Only finite zero-gross
  reversal produces an intentional cash book.
- Information through close D produces a target for the next canonical open.
  `{}` is an explicit move to cash; an absent target means hold. The last close's
  decision remains pending, with no forced liquidation. Each accepted strategy
  and control end state records ending holdings, ending receivables in cents,
  and pending decisions; a later-payment dividend or terminal entitlement is
  therefore not hidden merely because ending shares are zero.
- Membership and terminal-event filtering are as-known at the decision close.
  `known_from` and `effective_to_known_from` identify the first usable decision
  session, not an unqualified publication date. A later-learned departure is not
  filtered retrospectively; an infeasible execution fails.
- Event dates must already be canonical sessions. A non-session payment date is
  credited on the next supplied session. Vendor-date normalization is not
  supported: the dataset adapter must do it and conservatively advance a mere
  publication timestamp to its first usable decision session.
- Prices are raw plus explicit split/dividend/terminal cashflows. Adjusted-price
  inputs, inferred delisting values, forward fills, missing-name redistribution,
  taxes, cash interest, borrow rebates, and guaranteed borrow/fills are not
  modeled.
- Transaction cost and static slippage are charged once on actual traded
  notional. Borrow and negative-cash financing use left-endpoint notionals over
  close-to-open and open-to-close ACT/365F intervals. Participation uses complete
  trailing raw-dollar-volume history. These are declared simulation assumptions,
  not calibrated broker estimates.
- Synthetic fixtures prove mechanics, not authentic history. An authentic run
  still requires independently acquired membership, terminal events, actions,
  sessions, and source provenance. Source strings are declarations, not vendor
  verification; missing required data must be repaired in the input and rehashed,
  never substituted or pruned.
- The single weight-permutation control is exposure-matched but is not a complete
  randomization test. Block-bootstrap intervals are descriptive and appear only
  at sufficient sample size. Reexecuted historical data is not untouched
  confirmation, and unlogged human trials are not censused.
- Summary prerequisites are evaluated before the authoritative ledger commit.
  A remaining report-build or report-write failure after commit is explicitly
  classified, preserves the prior report and accepted evidence, and is repaired
  by an idempotent retry without recounting observations.

See also: [`../../../../r_strategies/CONTRACT.md`](../../../../r_strategies/CONTRACT.md)
and the [binding design](../../../../docs/superpowers/specs/2026-09-14-rstrat-strict-reliability-design.md).
