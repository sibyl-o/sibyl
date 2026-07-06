# dx-paper T1 stabilization Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:subagent-driven-development. Panel-review before merge.

**Goal:** Make the flaky OCaml dx-paper engine self-healing and self-diagnosing: a hang self-restarts (watchdog), an exception logs-and-continues instead of killing the scheduler (`Monitor.try_with`), the startup banner flushes (truthful post-mortems), and the IPC scratch dir self-heals — without changing pricing/risk/strategy code.

**Architecture:** Defensive + diagnostic. Two confirmed failure modes: (1) cold-start HANG = orphaned Async `Deferred` (gdb-confirmed: scheduler idle in its normal `epoll_wait` loop, no I/O). (2) `status=1` CRASHES (32/7d) = an uncaught exception whose cause is masked by unflushed stdout. T1 contains BOTH regardless of the exact culprit and instruments them so the next occurrence names itself.

**Tech Stack:** OCaml 5.1 + Jane Street Async, `Core_unix` (already a dep), systemd user unit. No new deps. Build: `cd ocaml && eval $(opam env) && dune build && dune test`.

## Global Constraints
- **Do not touch pricing / risk-ladder / strategy code.** Only the cycle-loop shell, IPC write primitive, systemd unit, sd_notify helper.
- **Watchdog liveness = cycle PROGRESS, not heartbeat.** `WATCHDOG=1` fires from the loop tail every iteration; if the loop wedges, pings stop → systemd restarts. Never a separate timer that pings while the loop is dead.
- **`Monitor.try_with` must LOG the caught exception with backtrace** (this is how we finally learn the crash cause) and then continue the loop — and still pet the watchdog on the catch path.
- **Fail-safe:** the sd_notify helper is best-effort — if `$NOTIFY_SOCKET` is unset or the send fails, do nothing and never raise (the binary must still run under `Type=simple` / bare shell / tests).
- OCaml build must stay green (`dune build && dune test`); CI `ocaml` job arbitrates.

---

### Task 1: OCaml `sd_notify` helper (best-effort systemd datagram)

**Files:** Create `ocaml/lib/ipc/sd_notify.ml` (+ `.mli`); add to `ocaml/lib/ipc/dune` if modules aren't auto-globbed (check — dune usually globs). Test: `ocaml/test/test_sd_notify.ml` + wire into `ocaml/test/dune`.

**Interfaces:**
- Produces: `val notify : string -> unit` — best-effort send of a state string (e.g. `"READY=1"`, `"WATCHDOG=1"`) to `$NOTIFY_SOCKET`. No-op if the env var is unset. Never raises. Handles both filesystem sockets (`/path`) and Linux abstract sockets (`@name` → leading NUL).

- [ ] Step 1: Write the failing test (`test_sd_notify.ml`): with `NOTIFY_SOCKET` unset, `Sd_notify.notify "READY=1"` returns `()` and does not raise. With `NOTIFY_SOCKET` set to a bound `SOCK_DGRAM` unix socket in a tmp dir, `notify "WATCHDOG=1"` delivers the bytes `WATCHDOG=1` (bind a receiver socket, set env, notify, `recvfrom`, assert). Guard: a malformed/nonexistent socket path → `notify` still returns `()` (best-effort).
- [ ] Step 2: `cd ocaml && eval $(opam env) && dune test test/test_sd_notify.ml` → fails (unbound module).
- [ ] Step 3: Implement (`Core_unix`; mirror the codebase's best-effort-IO style from `bridge.ml`):
```ocaml
(* ocaml/lib/ipc/sd_notify.ml *)
open! Core

(* Best-effort sd_notify(3): send a state string to $NOTIFY_SOCKET as an
   AF_UNIX SOCK_DGRAM. No-op when NOTIFY_SOCKET is unset; never raises (this is
   liveness signalling, must not affect the trading loop). Linux abstract
   sockets ($NOTIFY_SOCKET starting with '@') use a leading NUL in the address. *)
let notify (state : string) : unit =
  match Sys.getenv "NOTIFY_SOCKET" with
  | None -> ()
  | Some raw ->
    (try
       let addr =
         if String.is_prefix raw ~prefix:"@"
         then "\000" ^ String.drop_prefix raw 1  (* abstract socket *)
         else raw
       in
       let fd = Core_unix.socket ~domain:Core_unix.PF_UNIX ~kind:Core_unix.SOCK_DGRAM ~protocol:0 () in
       Exn.protect
         ~f:(fun () ->
           let bytes = Bytes.of_string state in
           ignore
             (Core_unix.sendto fd ~buf:bytes ~pos:0 ~len:(Bytes.length bytes)
                ~mode:[] ~addr:(Core_unix.ADDR_UNIX addr)
              : int))
         ~finally:(fun () -> Core_unix.close fd)
     with
     | _ -> ())
```
`.mli`: `val notify : string -> unit`. (If `Core_unix.sendto`'s exact labels differ in this version, bind to the real signature — verify against the installed core_unix; the shape is socket→sendto→close, all under try/close.)
- [ ] Step 4: `dune test test/test_sd_notify.ml` → passes.
- [ ] Step 5: Commit `feat(ocaml): best-effort sd_notify helper for systemd watchdog`.

---

### Task 2: cycle-loop hardening (watchdog + Monitor.try_with + cycle-count-at-entry + timeout default)

**Files:** Modify `ocaml/lib/trading/trader.ml` (the `Deferred.repeat_until_finished` loop at `:1090-1133`, the `cycle_count` increment at `:922`, `run_with_strategy` sig `:1030`). Test: `ocaml/test/` (extend the trader/kill-switch test, or a focused loop test).

**Interfaces:** Consumes `Sd_notify.notify` (Task 1). `state.cycle_count` is `mutable` (`trader.ml:48`); the loop closure captures `state`.

**Context (verbatim loop, grounding-confirmed):** the paper driver passes `cycle_timeout_s = None` → `trader.ml:1106 None -> cycle_deferred` (UNBOUNDED — the orphaned-Deferred wedge site). `on_cycle` (`:1123`), `on_checkpoint` (`:1127`), `write_heartbeat` (`:1130`) run OUTSIDE any timeout. NO `Monitor.try_with` exists in the file.

- [ ] Step 1: Write failing tests: (a) a loop-body helper that raises on iteration 3, wrapped in the new `Monitor.try_with`, still reaches iteration 4 (exception logged+continued, not fatal); (b) `cycle_count` increments once per iteration INCLUDING a killed/early-return cycle (drive a cycle that early-returns via a tripped kill switch → cycle_count still advances). Model these on the smallest drivable unit; if the full loop is hard to drive, test the extracted decision (see below).
- [ ] Step 2: `dune test` → fails.
- [ ] Step 3: Implement four changes in the loop (`trader.ml:1090-1133`) + move the counter:
  1. **cycle-count-at-entry:** delete `state.cycle_count <- state.cycle_count + 1` at `:922`; add it at the TOP of the `else (` branch (before `let cycle_deferred = …` at `:1094`). NOTE: `run_strategy_cycle` reads `cycle_count` for modular scheduling (`:401 %10`, `:901 %rc.interval`, `:931 %50`) — moving the increment shifts these by one; that's acceptable (keep exactly ONE site). Document it.
  2. **cycle_timeout default:** change `:1105-1106` `None -> cycle_deferred` to use a generous default so the cycle is ALWAYS bounded: `None -> (match%bind Clock.with_timeout (sec default_cycle_timeout_s) cycle_deferred with `Result r -> return r | `Timeout -> <same timeout cycle_result as the Some branch>)`. Define `default_cycle_timeout_s = 120.` near the loop. (Factor the timeout-result construction so both branches share it.)
  3. **Monitor.try_with:** wrap the per-iteration body (from building `cycle_deferred` through the heartbeat write) in `Monitor.try_with ~rest:`Log (fun () -> …)`. On `Error exn`: log it loudly with the exception string + `Backtrace` (`Dx_log.log_event … ~event:"cycle_exception" ~fields:["exn", `String (Exn.to_string exn); "backtrace", `String (Backtrace.to_string (Backtrace.Exn.most_recent ()))]`) then fall through. This is the crash safety net AND the diagnostic that finally names the exit-1 cause.
  4. **watchdog ping:** after the try_with (unconditionally, before `after interval` at `:1132`), `Sd_notify.notify "WATCHDOG=1"` — fires on success, kill, timeout, AND caught-exception paths (the loop is progressing), so the watchdog pets iff the loop advances.
  5. **READY=1:** immediately before the loop starts (`trader.ml:1090`, after preflight binds), `Sd_notify.notify "READY=1"`.
- [ ] Step 4: `dune build && dune test` clean.
- [ ] Step 5: Commit `fix(ocaml): dx-paper cycle loop — watchdog ping, Monitor.try_with (log+continue), cycle-count-at-entry, default cycle timeout`.

---

### Task 3: IPC dir self-heal + flush startup banner

**Files:** Modify `ocaml/lib/ipc/bridge.ml` (`atomic_write` `:128-136`), `ocaml/bin/main.ml` (the unflushed startup banner ~`:1578-1612`). Test: extend `ocaml/test/` bridge test.

- [ ] Step 1: Failing test: `atomic_write ~path:"<tmp>/gone/heartbeat.json" ~content:"x"` where `<tmp>/gone` does NOT exist → currently `Error`; after fix → `Ok ()` and the file exists (dir self-healed).
- [ ] Step 2: `dune test` → fails.
- [ ] Step 3: In `atomic_write` (`bridge.ml:129-134`), before `Out_channel.write_all tmp_path`, add `Core_unix.mkdir_p (Filename.dirname path)` (inside the existing try, so a mkdir failure still becomes a returned `Error`, not a raise). This makes every engine-owned write (heartbeat, halt, greeks, vol_regime, positions) self-heal a wiped `/tmp/sibyl-dx`. Separately, in `main.ml` flush the startup banner: append `%!` to the banner `printf`s (or route through `Dx_log`) so it appears in the journal at emit time, not at exit — killing the "banner-before-exit is misleading" trap. Verify which print function the banner uses and flush it.
- [ ] Step 4: `dune build && dune test` clean.
- [ ] Step 5: Commit `fix(ocaml): atomic_write self-heals wiped IPC dir + flush startup banner`.

---

### Task 4: systemd unit — enable the watchdog

**Files:** Modify `deploy/systemd-user/sibyl-dx-paper.service`. (tmpfiles.d/sibyl-dx.conf already added.)

- [ ] Step 1: In `[Service]`: change `Type=simple` → `Type=notify`; add `NotifyAccess=main`; add `WatchdogSec=120`; add `TimeoutStartSec=90`. Leave `Restart=always` + the existing `RestartSec=20`/`RestartSteps=5`/`RestartMaxDelaySec=300` backoff + `StartLimitBurst=5`/`StartLimitIntervalSec=600`. Mirror the working in-repo pattern `deploy/systemd/sibyl-architect.service:8-18` (but user-scope + `NotifyAccess=main`).
- [ ] Step 2: Add a comment explaining the watchdog + that `READY=1`/`WATCHDOG=1` come from the OCaml loop (Task 1/2), and the deploy note: this needs an OCaml rebuild + `systemctl --user daemon-reload` + restart (Type=notify won't consider the service up until `READY=1`, so the OCaml MUST ship together).
- [ ] Step 3: `deploy/README.md` / config-validate: confirm no unit-lint gate rejects Type=notify user units (spot-check).
- [ ] Step 4: Commit `feat(deploy): dx-paper systemd watchdog (Type=notify, WatchdogSec=120)`.

## Deploy sequencing (in the PR body, for the operator)
1. Merge → rebuild OCaml on gmk (`cd ocaml && dune build`) — the daemon runs `_build/default/bin/main.exe`, so a stale binary = no READY=1 = Type=notify start-timeout. Rebuild BEFORE the unit swap.
2. `cp deploy/tmpfiles.d/sibyl-dx.conf /etc/tmpfiles.d/` (already applied manually).
3. `systemctl --user daemon-reload && systemctl --user restart sibyl-dx-paper`; watch for `READY=1` (service reaches `active (running)`) and `WATCHDOG=1` pings; confirm a hang now self-restarts within 120s.

## Follow-ups (T2/T3, out of this PR)
- Name the exact orphaned `Deferred` via a debug run with `ASYNC_CONFIG='((record_backtraces true))'` (now that Monitor.try_with will also log any exception, and the banner flushes, the next hang/crash is diagnosable).
- T2: `Supervised_cycle`/`Broker_io` layer (uniform timeout+retry+circuit-breaker+cycle-count+sd_notify), per-endpoint interruptible HTTP deadlines, move engine-owned state off tmpfs to `/var/lib/sibyl-dx`, bounded/reconcile-on-startup shutdown.
- T3: decompose the copy-pasted `on_cycle`/`on_checkpoint` across the 5 exchange commands around `Supervised_cycle`.

## Self-review
- Watchdog keyed to loop progress (ping at loop tail); Monitor.try_with logs+continues+pets on exception; cycle-count-at-entry; timeout default bounds the wedge site; dir self-heal; banner flush; unit Type=notify+WatchdogSec. Contains both confirmed failure modes + instruments the unconfirmed crash cause. No pricing/risk/strategy edits. ✅
