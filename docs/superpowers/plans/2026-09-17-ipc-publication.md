# IPC publication and persistent halt plan

User-authorized audit follow-up; draft only, no deployment or main merge.
Parent: the halt persistence draft (1d9a7c4bb), which includes #2255 test isolation.

1. Reproduce startup cleanup deleting an aged halt in both real bridges.
2. Exempt halt.json from age-based cleanup; explicit operator clear remains the recovery path.
3. Reproduce concurrent OCaml writers sharing a staging name; test actual simultaneous writers and complete payload visibility.
4. Replace fixed staging names (including schema initialization) with private exclusive temporary files and cleanup on failure. Preserve existing final-file last-rename-wins semantics; this does not supply queue ownership or read-modify-write serialization.
5. Independent review, targeted regressions, full pre-push and composed-stack verification.

Remaining: heartbeat update serialization/owner identity; signal TTL/instrument matching; durable Intent/Ack claiming and broker idempotency. No fsync/power-loss durability claim for ephemeral bridge snapshots.
