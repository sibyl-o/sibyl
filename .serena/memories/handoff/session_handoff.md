# Current session handoff — as of 2026-08-05 (evening)

Rolling pointer. Full detail for the latest session:
`mem:handoff/session_2026-08-05_ledger_identity_quotedgrid_edge_vs_market`.

## Where things stand

**main is at `84958ea6`.** Four PRs merged 2026-08-05: #1697 (ledger identity), #1701
(reseed quarantine + recurrence breaker, migration 062), #1704 (options kill-path crash +
meta-loop outcome measurement), #1706 (numerical-identity gate guard for #35 + research
loop input preservation). #1644 merged 2026-08-04 (equities SIP re-ingest + gate basis).

**Open: PR #1703 (draft)** — edge-vs-market comparator on the quoted grid, branch
`claude/quotedgrid-2026-08-05`, HEAD `38a3c0c3`. Panel-reviewed 7/7 and restructured into
a coverage + conditional-shape decomposition after the review found the single-number
design improper and biased toward the market. Read-only: no migration, no writer, no
production path touched. NOT merged — needs a merge call.

## The live number (first real edge-vs-market measurement)

```
coverage  model Brier 0.0275  market 0.0178   Δ -0.0097  CI [-0.0150, -0.0032]
shape     model RPS   0.1515  market 0.1004   Δ -0.0512  CI [-0.0636, -0.0388]
363 ladders / 150 events / 4 days   →  LOW SAMPLE, no verdict
```
The crypto model **loses** to the market, mostly on shape. Pre-registered read
**2026-08-19**; cohort accrues ~20-30 distinct events/day. Quote capture began 2026-08-02,
so there is no earlier data by construction.

## Open work, highest-value first

1. **#34 — time-critical.** Pre-registered verification of #1697 on the weather_ensemble
   settlement (`KXHIGHNY-26AUG05-B82.5`: 127 @ 6889¢; `KXHIGHLAX-26AUG05-B77.5`: 183 @
   11246¢). Three pre-registered outcomes incl. "no rows under either domain = a DIFFERENT
   defect, NOT a pass". If the window passes unobserved the pre-registration is spent.
2. **#30 — equities IEX-vs-SIP.** My A/B was INVALID (panel caught it). Live store
   re-pinned to IEX as mitigation; SIP assembly defects are real; root cause still open.
3. **#29 — doctor probe: shadow-vs-production ledger parity.** Got more valuable: it is
   exactly the probe that would have caught #35 automatically, and a probe REPORTS rather
   than gates, so it can sweep all domains at once.
4. **#35 follow-on (option B).** The #1706 guard stops the false signal; it does not
   restore a real one. While v18 is off, retraining crypto cannot move a single bracket
   probability. Needs the model re-coupled to the ladder. Research task, wants its own
   ticket.
5. **#20** weather quarantine (flag fails open); **#28** Alpaca ingester dedup (deliberate
   debt, guard test in place).

## Two corrections carried forward

- **`live_gate_mode` is PER-DOMAIN**: equities `mandatory`; crypto/economics/nfl/mlb/nhl/
  weather `advisory`. CLAUDE.md's unqualified "BOUND mandatory" line was wrong and #1706
  corrected it. Open the TOML, not the description.
- **A LADDER is `(event_ticker, model_id, model_version, predicted_at)`.** Grouping by
  `event_ticker` alone conflates models and snapshots and yields impossible statistics
  (winners-per-event mode of 5 on a one-winner partition).
