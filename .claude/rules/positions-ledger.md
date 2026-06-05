---
paths:
  - "src/sibyl/positions/**"
  - "src/sibyl/execution/**"
  - "src/sibyl/trading/festina/**"
---

# Positions ledger & money invariants

Paper-ledger drift is the most expensive recurring incident class (repeated
$1K+ phantom mismatches, false `daily_loss` halts). These invariants are the
edit-time complement to the `paper-ledger-debugger` agent: the rule prevents the
bug here, the agent diagnoses it after. (Distinct from `risk.md`, which is the
risk-gate hierarchy, not ledger accounting.)

## Money is cents, never floats

- All monetary values are **integer cents** (1–99 = implied probability %).
  No `float` for money anywhere on a fill/settle/PnL path.

## Diagnose from hard state, not logs

- Before calling a checkpoint "corrupt," compute the tracker invariant
  **with `open_cost_basis`** (an open lot is not corruption). The structlog
  `contract_id` field leaks across domain loops (a `bind_contextvars` with no
  clear), so log-line counts **mislabel** unrelated rows. Trust
  `paper_ledger_events` / `sibyl_events` / the checkpoint JSON — not grep counts.
- Clear `contract_id` contextvars between domain loops so diagnostics stay honest.

## Every write site emits a ledger event

- Each fill / settle / rebalance path **must** emit a `paper_ledger_events` row.
  A soak-fold diff (events vs checkpoint delta) should reconcile to zero.
- `from_checkpoint` must `record_fill` each open lot on load, or the shadow-log
  develops gaps that re-drift on the next boot (ADR-013).

## Foreign-contract contamination

- A book must only hold its **native** contracts. A non-futures book holding an
  `MES`/`MESM26` lot is contamination (the 2026-06-05 root cause), not a valid
  position — guard at the emit/resolve boundary; never let a reseed bake it in.

## Cross-client state mirroring

- Paper-only client methods (e.g. `settle_contract`) need a `hasattr`-gated
  mirror call from `LiveTrader` so PnL ↔ client state stay in sync; real
  exchanges no-op the mirror.

## Domain attribution

- Tag every emitted `Position`/fill with its `domain`. `TraderConfig` has no
  `domain` field, so without an explicit tag (or checkpoint-stem fallback) fills
  land as `"unknown"` and break per-domain reconciliation (ADR-009).
