# Current session handoff — as of 2026-08-06 (end of session)

Detail: `mem:handoff/session_2026-08-05_ledger_identity_quotedgrid_edge_vs_market` (prior
session), `mem:systems/backup_topology_and_offsite_scope_2026-08-06`,
`mem:systems/etc_sibyl_env_quoting_trap_2026-08-06`, and `docs/SESSION_LOG.md`
(2026-08-06 entry).

## State

**main is at `03ee67c3`.** Merged 2026-08-06: #1710 (WS-3 econ binary-strikes Brier),
#1703 (edge-vs-market comparator), #1645 (release-gate graphql), #1695 (cryptography),
#1708 (/sync closeout), #1713 (rv-soak depth producer). Closed: #1561 (stale dependabot).

**OPEN: PR #1714** — DR runbook corrections + `scripts/verify_offsite_archive.sh`.
Panel-reviewed 7/7, all findings applied, needs a merge call.

**gmk** is at main, fleet is **0 failed units** (was 15). Offsite backup healthy at
**0.81 / 10 GB**.

## Open work

1. **#1712 / task #36 — incident signature explosion.** Overlapping unit-liveness sets
   never supersede (strict-containment only), so one flapping unit spawns N issues. 5
   issues for `crypto-on-freshness` alone. Honest distinct-problem count ~10, not 23.
   Three fix options sketched on the issue; wants a design pass.
2. **#30 — equities IEX-vs-SIP root cause.** Mitigation IS live (store re-pinned to IEX);
   the SIP assembly defects are real and unexplained.
3. **#29 — doctor probe: shadow-vs-production ledger parity.** More valuable than when
   filed: it is exactly the probe that would have caught #35 automatically, and a probe
   REPORTS rather than gates so it can sweep all domains at once.
4. **#20** weather quarantine (a flag fails open); **#28** Alpaca ingester dedup
   (deliberate debt, guard test in place — do it next time either script changes).
5. **#35 follow-on (unticketed).** The #1706 numerical-identity guard stops the false
   signal but not its cause: while `SIBYL_CRYPTO_V18_DENSITY` is OFF, the crypto bracket
   ladder is `lognormal_p_above(spot, vol, tte)` with zero learned parameters, so
   retraining crypto cannot move a single bracket probability. Re-coupling the model to
   the ladder is a research task.

## Dates that matter

- **2026-08-19** — pre-registered read of the edge-vs-market comparator. Cohort accrues
  ~20-30 distinct events/day. Do NOT read it early.
- **2026-08-08** — the M2/arms decision (the 8 `sibyl-strat@*` arms remain deliberately
  `disabled`; they were cleared out of a stale `failed` state, not re-enabled).

## Verified this session

**#34 PASSED.** The #1697 ledger-identity fix confirmed on live settlement data against a
prediction registered before the outcome: `KXHIGHNY-26AUG05-B82.5` settled
`+5811` under **`weather_ensemble`** — the same domain as its fills — at 00:03:27. The
separate `weather` settlement (−250) for the same contract is correct: two books, two
identities, two coherent folds.
