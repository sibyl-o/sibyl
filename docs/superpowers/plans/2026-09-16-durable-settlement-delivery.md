# Durable settlement delivery implementation plan

**Goal:** Connect durable settlement/measurement admission and targeted retry to the factory.
**Spec:** ../specs/2026-09-16-durable-settlement-delivery.md
**Architecture:** SQLite admission/receipt/outbox journal, role IDs, scoped PG polling.
**Constraints:** isolated worktree; no production changes; preserve anonymous legacy evidence;
no exactly-once claims; callbacks may repeat after crash between effect and receipt.

- [x] Reproduce current measurement loss and capture admission/restart failing tests.
- [x] Implement journal and worker with explicit target IDs, retained failures and process ownership.
- [x] Connect factory IDs, durable ledger/scoreboard callback seams and producer receipts.
- [x] Implement PG unique event keys, scope filtering, outbox/reconnect and safe paged scans.
- [x] Add explicit offline legacy mapping, preserving source evidence.
- [x] Run targeted tests, full pre-push, independent review; commit without pushing.

Completed source: `1f98f4d8f4012f1869749d5bcc9a7b9be226e484`.
Full gate exited 0 on 2026-09-17; independent rereview resolved both P1 findings.
Evidence and remaining effect-level work are recorded in
`../../audits/2026-09-16-durable-settlement-delivery.md`.
