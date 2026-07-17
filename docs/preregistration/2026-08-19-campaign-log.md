# Aug-19 campaign log — dated observations (NON-NORMATIVE)

Companion to `2026-08-19-decision-protocol.md`. This file records dated
**observations and sanctioned executions** during the frozen campaign window.
It is deliberately SEPARATE from the protocol: nothing here changes a rule,
threshold, family, or booking convention — rule changes happen only via §9
amendments in the protocol itself. Entries are append-only.

---

## 2026-07-17 — ADR-023 §3-D4 kills executed: butterfly + gamma_scalp

**Execution.** Operator-approved 2026-07-17 (panel-consulted 6/7 legs the
prior day; butterfly 6/6, gamma_scalp 5/6 with one dissent). Both
`sibyl-strat@butterfly` and `sibyl-strat@gamma_scalp` disabled per the kill
evaluator's standing prescription (breaches recommended daily since ~Jul-14;
at execution: butterfly drawdown 193.4% of the $10k base, gamma_scalp 83.8%
at its Jul-14 trough). Kill-path execution is NOT a booking change (protocol
§ "safety kills are never delayed"). Per the protocol's own frozen rule
("a pre-look-killed sleeve keeps its Family-A slot with its series through
the kill date"), both slots remain occupied by the frozen series — this log
restates that rule, it does not create it. Remaining active arms: 8.

**gamma_scalp dissent, recorded honestly.** Its NAV had v-shaped to 3.15x
base by execution; one panel leg argued the trough breach was a mark-noise
artifact and the kill metric therefore unmeasured. The majority position —
adopted — is that overriding a fired pre-registered trigger after observing
the recovery is exactly the post-hoc discretion pre-registration exists to
prevent; the mark-quality finding belongs in the INTERPRETATION of the
evidence (below), not the execution of the kill.

**Observation — mark-noise domination (applies to ALL 10 strat@ arms).**
The read-only mark-quality check (2026-07-16/17) found both killed arms
sized positions with NO reference to their 1,000,000-cent attribution base
(shared Alpaca paper account; no per-sleeve margin constraint): butterfly
cash −$39.3k (~4x base) across 7 lopsided partial-fill legs (not
butterflies; one held leg's live NBBO was 178% relative width — its mid is
fiction), gamma_scalp cash −$123.3k (~12x base) across 26 positions incl.
24-25-lot near-dated straddle legs. Consequence: NAV/drawdown on these
series is hypersensitive to option mark noise BY CONSTRUCTION, and daily
swings of ±50-300% of base were observed. **Observation: both frozen series
exhibit mark-noise-dominated structural characteristics** — reviewers of the
Aug-19 look numbers will find these series' variance reflects mark noise as
much as strategy P&L; the same structural caveat would have applied to the
8 never-traded arms had they traded.
Codifying a per-sleeve sizing constraint is post-look work (a booking-layer
change — forbidden during the freeze).

## 2026-07-17 — E4: 3,226 unsettleable economics orphans quarantined

Operator-approved (panel 6/6). The Jun-30/Jul-1 dup-flood's strike-less
event-level ids (KXPAYROLLS 2,653 + KXRATECUTCOUNT 573) are unsettleable by
construction (parser threshold=None). Annotation-only UPDATE set
`quarantined=TRUE, quarantine_reason='unresolvable_instrument:...'` — fact
columns untouched (fix-forward). The reason-string taxonomy
(`unresolvable_instrument:` vs `lookahead_contaminated:`) preserves the
distinction from the MLB precedent. Paired read-side fix: measurement_health
ledger queries now exclude quarantined rows (mirroring the scoreboard
readers), so the known-cause stale_open artifact cannot redden the health
signal at the Aug-19 look.
