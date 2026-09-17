# IPC publication and halt cleanup audit

## Reproduced defects

Both DXBridge initialization and OCaml Bridge.create deleted an aged,
self-produced halt.json during routine stale-file cleanup. Real bridge restart
regressions failed in both languages, independently of the earlier risk-state
restore/read fixes. A stop is persistent state and has no automatic age expiry.

OCaml atomic_write staged all writes at one path + '.tmp'; eight simultaneous
OCaml domains writing 40 payloads each produced 276 failed writes/incomplete
reads in the regression. The existing 'concurrent' test used successive writes
and did not exercise this interleaving. Failure to rename also left staging
files behind.

## Change

Exempt halt.json from age-based cleanup in both languages. Preserve explicit
clear/recovery APIs and the #2199 owned startup-latch recovery policy.

Create private, exclusive staging files in the destination directory, write and
close them, atomically rename, and clean up this call's staging file on failure.
Schema initialization uses the same helper. Keep parent-directory self-healing
from #2255. Final-file semantics remain last successful rename wins; no queue,
per-book ownership or read-modify-write serialization is claimed.

## Evidence

- Python actual aged-halt restart red: 1 failure; repaired IPC module: 44 passed.
- OCaml actual aged-halt restart red: 1 failure.
- Simultaneous writes and failed-rename cleanup both failed before repair.
- Repaired OCaml IPC executable: 41 passed, including 320 concurrent writes,
  observed whole-payload membership, cleanup and existing bridge cases.

All probes use explicit temporary directories. No live IPC, broker, database or
engine was operated. Full gate and independent review receipts follow separately.

## Limits

This is atomic snapshot publication, not disk power-loss durability. Shared
heartbeat read-modify-write and per-book ownership remain open; signal freshness,
full contract identity and durable order claiming remain separate queued work.
