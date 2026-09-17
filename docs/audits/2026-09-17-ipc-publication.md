# Concurrent IPC publication audit

## Reproduced defect

OCaml atomic_write staged all writes at one path + '.tmp'; eight simultaneous
OCaml domains writing 40 payloads each produced 276 failed writes/incomplete
reads in the regression. The existing 'concurrent' test used successive writes
and did not exercise this interleaving. Failure to rename also left staging
files behind.

## Change

Create private, exclusive staging files in the destination directory, write and
close them, atomically rename, and clean up this call's staging file on failure.
Schema initialization uses the same helper. Keep parent-directory self-healing
from #2255. Final-file semantics remain last successful rename wins; no queue,
per-book ownership or read-modify-write serialization is claimed.

## Evidence and scope

Both simultaneous writes and failed-rename cleanup failed before repair.
The repaired OCaml IPC executable passed, including 320 concurrent writes,
observed whole-payload membership, cleanup and existing bridge cases.
Full gate and independent review receipts follow separately.

A second probe confirmed aged-halt deletion on the current-main base. Composition
inspection showed draft #2218 already fixes it in both languages; this patch
excludes that duplicate change and retains #2218 as the halt-cleanup dependency.
No live IPC, broker, database or engine was operated.

## Limits

This is atomic snapshot publication, not disk power-loss durability. Shared
heartbeat read-modify-write and per-book ownership remain open; signal freshness,
full contract identity and durable order claiming remain separate queued work.
