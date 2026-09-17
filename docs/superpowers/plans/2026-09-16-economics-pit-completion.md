# Economics historical-input completion

Scope: replace revised/current macro inputs on historical evaluation and CPI
training paths with explicit FRED real-time vintage captures. Preserve original
CPI/Fed target contracts and source archive. Draft-only, no production training.

1. Capture/import finite FRED series at an explicit real-time date, preserve raw
   JSON and sanitized request identity, validate units/range/pagination/values.
2. Materialize each decision's macro context from a vintage strictly before its
   New York calendar date; never fall back to current parquet or a shared dict.
3. Make the backtester disclose research/shared-context vs historical-vintage
   evaluation and synthetic-vs-observed price provenance. The autopilot requires
   declared artifact training cutoff and scores only later supported events.
4. Require the same retained vintages for original-monthly-CPI R training; export
   data cutoff and input hashes with the fitted artifact. Tiny fixtures only here.
5. Verify missing, revised, future, conflicting and paginated captures fail
   closed. Review and run repository gates before publishing a draft.

Primary protocol references: FRED series/observations and real-time-period docs.
FRED dates have day-level resolution; the previous calendar date is deliberately
conservative for intraday decisions. Source captures are retained audit evidence,
not cryptographic upstream attestations or proof of historical execution.

## Completed 2026-09-17

All five code steps implemented for the bounded monthly-CPI contract. Autopilot
uses an explicit SIBYL_ECONOMICS_EVALUATION_PLAN, snapshots both contenders' common
inputs once, and verifies loaded artifact training metadata against those retained
inputs. Economics bootstrap fails closed without a baseline. Added archive
capture/import module CLI and real R preparation/Python posterior/autopilot tests.
897 bounded tests, six-module mypy and changed-file Ruff passed. Full gate belongs
to root's isolated #2255 composition; independent exact-head review remains next.
See docs/audits/2026-09-17-economics-pit-evaluation.md for input format, evidence and
remaining non-CPI/execution/deployed-state limits.
