# Settlement Context and Tracker Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans inline, task by task.
> No parallel source edits are assigned in this isolated worktree.

**Goal:** Supply canonical immutable callback identity, then commit tracker state
and applied identity together without guessing legacy inclusion.

**Architecture:** Add a separate context-aware dispatch method with literal-True
completion while preserving old callback APIs. A subsequent managed local state
store will share owners by the current domain-set partition and atomically fold
canonical operations, with an explicit baseline classification contract.

**Tech Stack:** Python 3.13+, standard-library dataclasses/SQLite, pytest.

**Spec:** Read-only approved inventory and design:
`/private/tmp/settlement-context-g1-design-20260917.md`.

## Global Constraints

- Base `39864a0b76875dcbef1e329f81294d54b4edbf4b`; isolated worktree only.
- At-least-once callbacks; no global exactly-once or recipient-generation claim.
- No production DB/state operations, importer execution against existing state,
  deployment, training, package installs, pushes or other agent file edits.
- Do not edit calibration or lessons; preserve their current receipt behavior.
- Shared domain-set aggregation must remain explicit; do not make effects per-book.
- Legacy JSON cannot prove canonical applied keys. Never infer them from weak
  contract/time keys, class names, import timestamps or local SQLite row IDs.
- Focused hermetic checks only here; root owns the full combined gate.

## Task 1: Independently reviewable context commit

**Files:** create `src/sibyl/learning/settlement_delivery_context.py`; modify only
`src/sibyl/learning/durable_settlement.py:replay_pending`; create
`tests/unit/learning/test_settlement_delivery_context.py` and audit evidence.

**Interfaces:** immutable `SettlementDeliveryContext(schema_version, scope,
event_key, channel, target_id, payload_digest, producer_model_id,
producer_model_version, recipient_generation=None)`. New optional subscriber API:
`on_settlement_delivery(event, context) -> bool`. Existing event-only callbacks
retain their signature and completion semantics.

- [x] Write real-bus regressions for stable context after failed attempt/restart,
  target/channel/scope separation, frozen original payload digest, producer
  attribution and explicitly unknown recipient generation. Verify immutability.
- [x] Add a context-only subscriber with no legacy method, and a legacy subscriber;
  prove both dispatch. Assert new method returns None/1 stay pending, True completes.
  A TypeError inside the new callback must not fall through to another method.
- [x] Run this new test module and record expected failures before implementation.
- [x] Implement frozen dataclass and dispatch:

  ```python
  contextual = getattr(sub, "on_settlement_delivery", None)
  if contextual is not None:
      if contextual(event, context) is not True:
          raise RuntimeError("consumer did not acknowledge completion")
  else:
      callback = getattr(sub, "on_settlement_durable", None)
      if callback is None:
          callback = sub.on_settlement
      if callback(event) is False:
          raise RuntimeError("consumer did not acknowledge completion")
  ```

  Build context using the stored row key/channel/target, bus scope and canonical
  JSON of the STORED payload; producer attribution is only a copied event fact.
  Do not recompute event identity or supply the current registry generation.
- [x] Run new context tests plus existing durable bus/PG/proof tests, Ruff and
  changed-source mypy. Freeze a context-only commit for root review.

## Task 2: Baseline boundary contract before runtime activation

An unknown operation after import can be either new or historical PG recovery.
The existing wire persists no admission epoch. A timestamp or local rowid cannot
prove which. Before implementing/activating the managed tracker, select one
explicit contract with root:

1. Bounded exact-operation allowlist import: included/excluded keys are known;
   unknown keys always hold, including future keys until explicitly classified.
2. Durable admission-epoch extension through local admission and PG recovery:
   unclassified old epochs hold; only proved new epochs accept new operations.

Context implementation does not need this decision and must not invent an epoch.
Once selected, write the store/import/reader red cases against that contract before
production edits. Existing ambiguous baseline owners must remain visibly held,
not silently omit a consumer or fall back to anonymous JSON writes.

### Selected bounded contract (root approved)

After the context-only freeze, use managed mode only through explicit configuration
or validated manifests. Otherwise preserve previous mode with visible
`legacy_at_least_once` status. Classified baseline imports accept only exact
included/excluded operation keys; unknowns remain held, including later unknown
operations. No admission epoch is introduced and no automatic cutover is claimed.
A new empty owner requires absence of legacy state and pending legacy proof;
ambiguous factory initialization must report a held condition instead of silently
omitting the subscriber or falling back to an anonymous writer.
