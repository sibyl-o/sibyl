# Settlement restart recovery implementation plan

> **For agentic workers:** Use the TDD workflow for each step; parent coordinates
> independent review and draft publication.

**Goal:** Preserve failed local deliveries across sequential process restarts and
recover them only for explicit stable main-channel subscriber identities.

**Architecture:** Retain unresolved startup rows in every snapshot. Explicit
recovery binds compatible IDs to subscribers and uses the existing single
retry drainer; inspection never acknowledges a callback.

**Tech Stack:** Python, existing SettlementBus, JSONL, pytest.

**Spec:** `docs/audits/2026-09-16-settlement-restart-replay.md`.

## Constraints

- No PgEventBus/factory activation, services, DB access, or migrations.
- Preserve SettlementEvent fields; parent owns economic-lineage additions.
- No identity inference from class names or broadcast replay.
- Preserve unknown/legacy/malformed rows and retry attempts.
- Existing max retry and overflow policy remains for active deliveries.
- Parent publishes drafts; no main merge, push, or coauthor trailers here.

## Task 1: Preserve pending rows through restart and inspection

Files: `src/sibyl/learning/settlement_bus.py`,
`tests/unit/learning/test_settlement_restart.py`, existing persistence tests.

- [x] Reproduce unrelated-publish overwrite and delete-on-read with real files.
- [x] Load raw startup rows; carry them through every atomic replacement.
- [x] Make replay inspection nondestructive and tolerate a bad individual row.
- [x] Verify those regressions plus existing field round trips.

## Task 2: Recover only explicit subscribers

Files: same bus and restart test module.

- [x] Write red tests using `subscribe(sub, subscriber_id="ledger:nfl:v1")`
  and `replay_pending()`; assert the failed subscriber alone receives the old
  event, even with a same-class sibling and measurement subscriber registered.
- [x] Persist format version, main channel, subscriber ID, and attempt count.
- [x] Reject empty/duplicate identities; never infer a legacy class-name match.
- [x] Claim compatible startup rows only within available queue capacity.
- [x] Keep callbacks outside locks and retained in-flight until reconciled.
- [x] Verify failed retry across another restart keeps the incremented attempt;
  malformed/unknown/legacy rows remain, with no accidental broadcast.
- [x] Independent review: reproduce malformed outcome corruption in the real
  calibration consumer; validate typed event scalars before automatic recovery,
  preserving legacy inspection and invalid quantity coercion.

## Task 3: Document and verify

- [x] Update the learning README and audit with the opt-in contract and limits.
- [x] Run focused bus/reentrancy/PG field/provenance round-trip tests.
- [x] Run full `just pre-push` with `BASE_REF` pinned to the prior draft SHA.
- [x] Commit reviewable changes and provide parent SHA, evidence, and limits.

## Composition follow-up: unknown-side compatibility

- [x] Reproduce a valid producer-shaped empty side with explicit unknown marker.
- [x] Allow only that exact shape, preserving strict malformed-scalar rejection.
- [x] Verify recovery retains PnL while real calibration skips unknown-side data.
- [x] Correct the producer helper's stale docstring without behavior changes.
- [x] Obtain quick independent re-review and rerun the full pre-push gate.
