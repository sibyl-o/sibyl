# Settlement proof delivery follow-up

Scope: preserve supplied weather target and realized-source evidence through
position/forecast producers, local admission, PG/JSON replay and ledger receipts.
Base: `7cf9140f7452909a2f1c9c96323376e168e5d645`; physical source producers depend
on drafts #2233/#2236. Shared optional fields match their canonical definitions;
migration 068 already exists in the base. No existing database migration or
operational replay; real PG checks use a disposable local fixture only.

- [x] Red tests: real local journal restart, conflicting duplicate proof,
  producer forwarding, measurement and position completion evidence.
- [x] Copy canonical optional fields/serialization/ledger writes; forward proof
  through producer helpers and verify all provided evidence before receipt.
- [x] Focused hermetic tests and lint/type checks; no push.
- [x] Reproduce independent forecast-to-position evidence-overwrite finding;
  guard the accounting UPDATE atomically, preserve absent evidence, and verify
  seven upgrade cases on SQLite restart and real temporary PostgreSQL.
- [x] Repair migration 069 typed metadata and run static migration health tests.
- [ ] Independent rereview of the evidence-upgrade repair.
- [ ] Root review and full verification in the composed tree.

None fields remain compatible. Supplied proof is never discarded or guessed.
Missing/conflicting existing ledger proof remains pending; no historical scalar
repair here. Callback retry is at least once; no transactional exactly-once claim.
Full verification belongs to root's composed tree with the temporary-IPC test seal.
Focused evidence: `../../audits/2026-09-17-settlement-proof-delivery.md`.
