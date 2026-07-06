# dx-paper T2 — I/O supervision + prompt shutdown (design)

**Status:** approved scope (2026-07-06). Second tier of the dx-paper remediation (T1 = watchdog + IPC self-heal, merged #1212).

**Goal:** make every exchange HTTP call time-bounded and fail-fast, kill a live-but-wedged engine, and make shutdown prompt — closing the remaining unbounded-I/O and slow-shutdown surfaces T1 left open.

**Architecture:** one keystone (a per-request deadline in the shared REST transport) plus three small complements. All OCaml; no systemd unit change (the unit is already `Type=notify` from T1), so deploy is a binary rebuild + restart — no unit swap, no sudo.

**Tech stack:** OCaml, Jane Street Async (`Clock.with_timeout`, `Ivar`, `Deferred.choose`), `cohttp-async` (already the transport; supports an unused `~interrupt` arg). Tests: Alcotest under `ocaml/test/`.

---

## Why these four (and why NOT off-tmpfs)

Three read-only investigations (2026-07-06) grounded the scope:

- **HTTP layer:** all exchange I/O funnels through `alpaca_rest.ml::request_with_retry` (and structurally-identical `kalshi_rest.ml`, `polymarket_rest.ml`), using `Cohttp_async.Client.{get,post,delete}` with **no per-request timeout**. The `EXCHANGE` interface (`exchange_intf.ml:17-44`) is uniformly `Deferred.t` (real async, no thread pool), so a `Clock.with_timeout` deadline is mechanically trivial and needs **no interface change**. The flagged unbounded calls (`on_cycle`/`on_checkpoint` `get_positions`/`get_balance` at `main.ml:1623/1655/1665/1675`) run *outside* the cycle timeout — but they all go through the transport, so bounding the transport bounds them.
- **Shutdown:** the observed ~59s shutdown is **not** reconcile-on-shutdown (that path was a no-op: 0 orders, 0 positions). It is the un-interruptible `let%bind () = after interval in` (`trader.ml:1189`, `interval=60s` for csp) — SIGTERM only sets `running<-false` (`main.ml:1600`), which the loop reads solely at its top (`trader.ml:1126`). The fix is to make the sleep interruptible, not to invert reconcile.
- **State:** the durable checkpoint (positions/balance/cycle_count/kill-switch/pnl/greeks) is **already** off-tmpfs at `data/dx_paper_alpaca_checkpoint.json` (atomic tmp+rename). T1 already stopped the tmpfiles deletion. Only `halt.json` is durable-worthy, and moving it needs a base_dir *split* (producer IPC — `spot_prices.json`, `options_chain.json`, … — must stay in the shared `/tmp/sibyl-dx` rendezvous). Net benefit is sticky-halt-across-reboot only. **Dropped as YAGNI.**

Deferred to **T3**: the 5-way `on_cycle`/`on_checkpoint` duplication across exchange commands, and restoring the checkpoint at paper-alpaca startup (currently write-only; harmless for a CSP wheel that flattens on shutdown).

---

## Component A — transport request deadline (keystone)

**Files:** `ocaml/lib/exchange/alpaca_rest.ml` (primary), `ocaml/lib/exchange/kalshi_rest.ml`, `ocaml/lib/exchange/polymarket_rest.ml`; config field in `ocaml/lib/config/schema.ml` + `ocaml/lib/config/config.ml`.

**What:** bound every individual HTTP attempt inside `request_with_retry`. Wrap each `Cohttp_async.Client.{get,post,delete}` call in `Clock.with_timeout (sec http_timeout_s)`, AND pass `~interrupt:(Clock.after (sec http_timeout_s))` so the socket/connection is actually torn down on timeout (with_timeout alone would leak the fd/connection). On `` `Timeout `` → return the same `Error` shape the retry loop already handles, so a timeout counts as a retryable failure (existing 3-retry + backoff logic unchanged), and after retries exhaust it surfaces as `Error "request to <uri> timed out after <n>s"`.

**Deadline is per-attempt, not total:** each network attempt is bounded; worst case ≈ `http_timeout_s × (1 + retries)` + backoff — finite, no infinite hang. Component B then prevents *repeated* worst-case waits.

**Default & config:** the deadline defaults to a module-level constant `default_http_timeout_s = 10.0` in the rest client. Threading a `http_timeout_s` config field through to the client constructor is a **nice-to-have** — if the plumbing (schema → config → `Alpaca_client.connect` → rest `t`) is disproportionate, ship the constant and leave a `?http_timeout_s` optional arg on the rest constructor (default the constant) so a config override can be wired later without touching the transport. The keystone value is the deadline existing, not its configurability.

**Transitively fixes:** the unbounded `on_cycle`/`on_checkpoint` calls, the pre-loop startup fetch (`main.ml:1560-1571`), the in-cycle calls (already under the shared cycle timeout, now also per-call bounded), and `graceful_shutdown`'s cancel/flatten/fetch calls (`trader.ml:1319-1392`) — so shutdown needs no separate timeout work.

**Tests (`ocaml/test/test_alpaca_rest_timeout.ml`, new):** primary approach — extract the deadline wrapper as a pure, transport-agnostic helper `with_request_deadline : float -> (unit -> ('a,string) Result.t Deferred.t) -> ('a,string) Result.t Deferred.t` and unit-test it: against `Deferred.never ()` it returns `Error` containing "timed out" in ~`timeout_s` (assert via a short timeout like 0.05s, not wall-clock coupling); against an immediate `Ok` it passes the value through; against an immediate `Error` it passes the error through. Then `request_with_retry` uses this helper around each cohttp call. (A full stub HTTP server is unnecessary and flaky — the helper is the seam under test.)

---

## Component B — transport circuit breaker

**Files:** new `ocaml/lib/exchange/circuit_breaker.ml` (+ `.mli`); wired into `alpaca_rest.ml` (and kalshi/polymarket) `request_with_retry`.

**What:** a per-rest-client breaker. States: **Closed** (normal), **Open** (fail-fast), **Half-open** (one probe allowed).
- Count **consecutive** request failures (a request that exhausts retries → one failure; timeout or transport `Error` both count). Success resets the count to 0.
- **Trip** Closed→Open after `breaker_max_consecutive_failures` (default **3**) consecutive failures. Record `opened_at`.
- While **Open** and `now - opened_at < breaker_cooldown_s` (default **30.0**): return `Error "circuit open for <exchange>"` immediately, **without a network call**.
- After cooldown → **Half-open**: allow exactly one request through; success → Closed (reset), failure → Open (reset `opened_at`).

**State:** a mutable record held in the rest client `t` (one breaker per connection). Time via `Time_ns.now ()` (a hangless read; in tests inject a `~now` thunk so the cooldown is deterministic — do NOT use wall-clock in assertions).

**Interface (`circuit_breaker.mli`):**
```
type t
val create : ?max_consecutive_failures:int -> ?cooldown_s:float -> unit -> t
(* Returns `Allow to proceed, or `Reject reason to fail-fast. *)
val before_request : t -> now:Time_ns.t -> [ `Allow | `Reject of string ]
val record_success : t -> unit
val record_failure : t -> now:Time_ns.t -> unit
val state : t -> [ `Closed | `Open | `Half_open ]
```
`request_with_retry` calls `before_request`; on `` `Reject r `` returns `Error r` immediately; otherwise runs, then `record_success`/`record_failure`.

**Tests (`ocaml/test/test_circuit_breaker.ml`, new):** with injected `~now`: N failures trip Open; Open rejects without side effect; after cooldown → Half-open allows one; probe success → Closed; probe failure → re-Open; a success mid-streak resets the counter.

---

## Component C — zombie guard (consecutive-timeout self-restart)

**Files:** `ocaml/lib/trading/trader.ml` (the `run_with_strategy` loop, ~1125-1190).

**What:** a live engine whose cycle keeps **timing out** still pings the watchdog every loop tail (`Sd_notify.notify "WATCHDOG=1"` after the timeout result), so systemd's `WatchdogSec` can never catch it — it's "progressing" into a wall. Guard: track `consecutive_cycle_timeouts` in `state`. Increment when `is_timeout` is true; **reset to 0 on any non-timeout cycle**. When it reaches `max_consecutive_cycle_timeouts` (default **3**), log a structured `zombie_exit` event (with the count) and `exit 1` — `Restart=always` (+ `RestartSec` backoff, `StartLimitBurst=5/600s` containment) recovers a fresh process. Wall-clock budget: each *unproductive* (wedged) iteration costs ≈ `cycle_timeout` (60s) + `interval` (60s) ≈ **120s**, so the default threshold of 3 self-restarts after ≈ **6 min** of continuous timeouts (not ~5 min — a wedged iteration is a full cycle-timeout plus the inter-cycle sleep, not just the timeout).

**Why timeouts only (not errors):** a timed-out cycle is unambiguously wedged. A kill-switch/halt cycle returns *quickly* with a `KILLED` error (not a timeout), so this guard cannot false-fire on an intentional halt — a halted engine must stay up. (Do not count `result.errors` non-empty; count only `is_timeout`.)

**Where to exit:** after the `WATCHDOG=1` ping and before `after interval`, so the last timeout is fully logged. Use the engine's existing exit path if one exists (grep `Shutdown.exit`/`exit`); otherwise `Core.exit 1` after flushing logs (`Out_channel.flush`).

**Config:** `max_consecutive_cycle_timeouts : int` (default 3) on the trader config, or a module constant if config plumbing is disproportionate — implementer's call, but it MUST be overridable in tests.

**Tests (`ocaml/test/test_cycle_timeout.ml`, extend):** drive `run_with_strategy` with an injected cycle that always times out (reuse the existing timeout test seam) and a small threshold; assert the process-exit path is invoked (inject an `~on_zombie` hook instead of a real `exit` so the test can observe it — the loop calls `~on_zombie ()` which defaults to `fun () -> Core.exit 1`; the test passes a hook that sets a ref and stops the loop). Assert a single timeout followed by a healthy cycle does NOT trigger it (counter resets).

---

## Component D — interruptible inter-cycle sleep (prompt shutdown)

**Files:** `ocaml/lib/trading/trader.ml` (state + loop), `ocaml/bin/main.ml` (paper_alpaca signal handler).

**What:** add `mutable shutdown_requested : unit Ivar.t` to the trader `state` (init empty in `create_state`). Replace the loop's `let%bind () = after interval in` (`trader.ml:1189`) with a race:
```
let%bind () =
  Deferred.choose
    [ Deferred.choice (after interval) (fun () -> ())
    ; Deferred.choice (Ivar.read state.shutdown_requested) (fun () -> ()) ]
in
```
Add a helper `request_shutdown : state -> unit` that does `state.running <- false; Ivar.fill_if_empty state.shutdown_requested ()`. The SIGTERM/SIGINT handler in `paper_alpaca_command` (`main.ml:1593-1600`) calls `request_shutdown trader_state` instead of only `trader_state.running <- false`. On shutdown, the sleep returns immediately → loop-top sees `running=false` → `` `Finished `` → `graceful_shutdown` (now transport-bounded via A) → prompt exit, well under `TimeoutStopSec=60`.

**Scope:** wire the handler in `paper_alpaca_command` (the deployed engine). The state field + loop race are shared by all commands automatically; other commands keep their existing handlers (they still work — the Ivar just never fills, so behavior is unchanged) and can adopt `request_shutdown` in T3.

**Tests (`ocaml/test/test_shutdown.ml` or extend `test_cycle_timeout.ml`):** start `run_with_strategy` with a long `interval` (e.g. 30s), call `request_shutdown state` shortly after the first cycle, assert the loop returns in well under `interval` (e.g. < 2s) and `state.running = false`.

---

## Global Constraints

- **No `EXCHANGE` interface change** (A is transport-internal; deadlines are not new signature params).
- **No systemd unit change** — the unit is already `Type=notify`/`WatchdogSec=300` from T1. T2 deploy = `dune build` + `systemctl --user restart sibyl-dx-paper`. No sudo, no unit swap.
- **All new timeouts/thresholds configurable, with the current-safe defaults** above (http 10s, breaker 3/30s, zombie 3). Defaults must not false-trip the deployed csp config (interval 60s, cycle_timeout 60s default).
- **The zombie guard must never fire on an intentional halt** (count `is_timeout` only, never `KILLED`/error cycles).
- **Tests must not use wall-clock for timing assertions** — inject `~now`/hooks; race against `Deferred.never ()` for hangs.
- **`Monitor.try_with`/`Clock.with_timeout` semantics from T1 are preserved** — A/C/D live inside the existing T1 loop structure; do not remove the T1 watchdog ping or the cycle timeout.

## Testing strategy

Unit (Alcotest) per component above; then full `dune build && dune test` green and `just pre-push` exit 0. Manual gmk validation after deploy: confirm a stalled request returns `Error` (not a hang) — observable indirectly via `cycle` logs staying healthy — and that `systemctl --user restart sibyl-dx-paper` now completes in ~seconds instead of ~59s (the D fix, the most user-visible signal).

## Deploy

Pure binary change. On gmk: `git pull` main (after merge) → `cd ocaml && eval $(opam env) && dune build` → `systemctl --user restart sibyl-dx-paper`. Verify the restart is now fast (D) and `journalctl` shows healthy cycles. No unit file, no tmpfiles, no sudo.
