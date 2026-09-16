# Durable settlement delivery implementation plan

**Goal:** Connect durable settlement/measurement admission and targeted retry to the factory.
**Spec:** ../specs/2026-09-16-durable-settlement-delivery.md
**Architecture:** SQLite admission/receipt/outbox journal, role IDs, scoped PG polling.
**Constraints:** isolated worktree; no production changes; preserve anonymous legacy evidence;
no exactly-once claims; callbacks may repeat after crash between effect and receipt.

- [ ] Reproduce current measurement loss and capture admission/restart failing tests.
- [ ] Implement journal and worker with explicit target IDs, retained failures and process ownership.
- [ ] Connect factory IDs, durable ledger/scoreboard callback seams and producer receipts.
- [ ] Implement PG unique event keys, scope filtering, outbox/reconnect and safe paged scans.
- [ ] Add explicit offline legacy mapping, preserving source evidence.
- [ ] Run targeted tests, full pre-push, independent review; commit without pushing.
