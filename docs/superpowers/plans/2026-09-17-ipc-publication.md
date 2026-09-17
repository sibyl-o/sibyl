# Concurrent IPC publication plan

User-authorized audit follow-up; draft only, no deployment or main merge.
Parent: the halt persistence draft (1d9a7c4bb), which includes #2255 test isolation.

1. Reproduce concurrent OCaml writers sharing a staging name; test actual simultaneous writers and complete payload visibility.
2. Replace fixed staging names (including schema initialization) with private exclusive temporary files and cleanup on failure. Preserve existing final-file last-rename-wins semantics; this does not supply queue ownership or read-modify-write serialization.
3. Independent review, targeted regressions, full pre-push and composed-stack verification.

Aged-halt cleanup was independently reproduced but is already repaired in #2218;
exclude duplicate changes here and preserve that prerequisite in the composed tree.
Remaining: heartbeat update serialization/owner identity; signal TTL/instrument matching; durable Intent/Ack claiming and broker idempotency. No fsync/power-loss durability claim for ephemeral bridge snapshots.
