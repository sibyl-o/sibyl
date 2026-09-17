# Canonical settlement callback context

Context-only foundation on effect-receipt base `39864a0b7`. This commit activates
no managed effect store, imports no baseline and changes no domain aggregation.

`DurableSettlementBus` now prefers `on_settlement_delivery(event, context)`.
The immutable context contains the original admitted scope, event key, channel,
target ID and canonical stored-payload digest. Producer model ID/version are
copied event facts. Recipient generation remains None: the current local journal
and PG target arrays do not carry an admission-time artifact generation.

The new callback completes only on literal True. None, False, integer1 and raised
exceptions stay pending. Existing `on_settlement_durable(event)` and legacy
`on_settlement(event)` keep their previous completion semantics. Dispatch never
catches TypeError to try a second method, so an error inside a partially applied
effect cannot invoke a different callback accidentally. Context-only subscribers
and event-only durable subscribers need no dummy legacy method.

Context derives from the stored row rather than recomputing an event key at
callback time or consulting current model/registry state. Re-admission with a
new publication timestamp keeps the original payload and context. The operation
key is `(scope,event_key,channel,target_id)`; consumers should never replace it
with class names or contract/time keys.

Validation: eight new real-journal tests failed before implementation. Final
focused context/durable/PG/proof/effect-receipt run: **139 passed** in2.52seconds,
`/private/tmp/settlement-context-final.log`. Ruff passed; mypy passed both changed
source files (`/private/tmp/settlement-context-mypy.log`). Recovery test exercises
the relay's verified-payload admission seam; no live PG or network was contacted.
Root owns full verification in the composed tree.

This enables scoped consumer idempotency work but does not itself make effects
idempotent. Existing JSON has no canonical applied receipts. Unknown historical
PG/re-emitted obligations cannot be classified by import time or local rowid.
The subsequent tracker contract uses explicit managed configuration and exact
baseline classifications; unknowns stay held. Default legacy mode remains
truthfully identified as at least once until managed activation is justified.
