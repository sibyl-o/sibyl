# Cross-language aggregate heartbeat repair

Base 49e0952efeb04efaee3fee7340fec2f011711a82; independent worktree, draft-only.
No live IPC, deployment, restart, broker action or required-owner claim.

1. Preserve heartbeat.json schema; all Python and OCaml bridge heartbeat writers
   coordinate through stable .heartbeat.lock and native flock in both languages.
   Never mix POSIX lockf/fcntl with flock. Open a fresh close-on-exec descriptor
   per call so concurrent Python threads / OCaml domains hold distinct open-file
   descriptions. Lock is never renamed or unlinked by writers or stale cleanup.
2. Bound contention with a monotonic 250 ms deadline and nonblocking retry. Error
   without any heartbeat write on timeout; no unlocked fallback. Hold lock across
   the complete read / preserve peer+correlation / timestamp own role / atomic
   publication operation. Close/release in every exception path and at process
   death. Missing heartbeat initializes; existing corrupt/unreadable JSON refuses
   overwrite rather than silently erasing the peer timestamp.
3. Both alive readers require finite-positive TTL and explicitly zoned timestamp
   with 0<=age<TTL. Invalid/corrupt evidence returns false. Keep threshold defaults
   and caller control policy. Observe existing aggregate role liveness honestly.
4. Red/fix tests: real cross-language processes and Python threads/OCaml domains;
   deterministic lock overlap, peer preservation, bounded timeout, crash release,
   stable lock through cleanup, reader bad/future/timezone-free values, invalid TTL.
5. Focused suites then full pre-push; independent exact-head review before draft
   publication. No push by this agent.

Read-only inventory: LiveTrader heartbeat task and edge scanner (even shadow)
write Python role; Trader.run writes DX after cycle/checkpoint. Trader's optional
consecutive-stale kill path is real but inspected main entrypoints do not pass
that option. Default remains warn-only. check_partner_or_halt and check_dx_alive
have no non-test production call sites in this source inventory. Required book /
producer identity, payload health, scheduler progress and boot/PID lifetime remain
separate work. Alert script, audit finding and dashboard also need a later scoped
repair of future-time / aggregate-mtime diagnostics; bridge/test/docs own this slice.

Lock references: Linux man-pages flock(2), fcntl_locking(2), Python fcntl docs;
installed Core_unix.mli exposes native flock and explicitly describes lockf as
fcntl. Fresh distinct opens are required; duplicated/shared descriptors are not
independent locks. Advisory locks require every writer to cooperate; mixed old
and updated daemons remain unverified and may still race. No rolling-deploy or
process-convergence claim follows from this source repair.

## Execution result

Steps 1–4 implemented and verified against real temporary files. Focused suites:
79 Python and 43 OCaml passed. Step 5 full pre-push exited 0: 229 Python passed /
8 skipped, 1,626 OCaml cases across 117 suites passed, static and drift gates
passed. Independent exact-head review and draft publication are assigned to the
parent agent. Evidence and intentionally open ownership/diagnostic gaps are in
[the audit](../../audits/2026-09-17-ipc-heartbeat-serialization.md).
