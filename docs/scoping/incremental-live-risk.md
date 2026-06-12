# Scoping: Incremental live risk — selective surface/Greeks recompute in the warm kernel

**Status:** proposal (not yet an ADR) · **Author:** OCaml-engine review loop, 2026-06-11
**Thread:** OCaml-engine improvement Thread 1 ("use OCaml to its fullest")

## TL;DR

Adopt Jane Street's `incremental` library to make the live vol-surface and
portfolio-Greeks recompute *selective*: when one underlying's spot/chain ticks,
refit only that surface and its options, not the whole book. A standalone PoC
(40 underlyings × 25 options) shows a **~35× wall-clock win** on a single-tick
update (1 SVI fit instead of 40; 25 Greeks instead of 1000; 1.23 ms vs 42.8 ms).

The one real design decision: this requires a **stateful component living in the
persistent `serve` daemon**, which is a deliberate exception to the current
"pure, stateless handlers" invariant (ADR-007). This doc proposes how to contain
that.

## Problem

Two hot paths recompute everything, every time:

1. **`Live_surface.calibrate_all`** (`lib/trading/live_surface.ml`) refits the SVI
   surface for *every* underlying in the chain on each batch (`Parallel.map` over
   all tickers). SVI calibration is Nelder-Mead — the expensive node. It is
   invoked by the **oneshot** `festina-write` CLI (`bin/main.ml:2131`), which is a
   fresh process per invocation, so there is no state to reuse across batches.

2. **`Portfolio_greeks_coordinator.aggregate`**
   (`lib/trading/portfolio_greeks_coordinator.ml:66`) re-sums every strategy's
   Greeks each cycle, and `estimate_signal_greeks` re-prices via Black-Scholes
   from scratch.

Because `festina-write` is a oneshot, Incremental cannot help it directly —
Incremental's payoff comes from **retaining the dependency graph across ticks** in
a long-lived process. We already have one: `sibyl-dx-kernel.service` / the
`serve` daemon (ADR-007), reachable over a Unix-domain socket.

## Why Incremental (measured)

PoC (`/tmp/incr-poc/`, standalone, depends only on `incremental` + `unix`):

| Scenario                         | SVI fits | Greeks | Wall time |
|----------------------------------|---------:|-------:|----------:|
| Cold stabilize (everything)      |       40 |   1000 |   53.8 ms |
| **One underlying ticks (Incr.)** |    **1** | **25** | **1.23 ms** |
| One underlying ticks (naive)     |       40 |   1000 |   42.8 ms |

The ~30 ns/node bookkeeping overhead the literature warns about is noise here
because each node wraps real work (a Nelder-Mead fit). Rule of thumb honored:
**coarse nodes wrap substantial computation; keep tight array math inside a
node**, never one node per scalar.

**Bonus synergy:** `live_surface.ml` notes *"domainslib + Async do not compose"*,
which is why the parallel calibration runs only in the synchronous `festina-write`
batch, never the Async trader loop. Incremental *resolves* this: per-tick work
becomes small enough (1 fit) that single-threaded recompute is fine — and
Incremental is single-threaded, so it composes cleanly with Async. We trade
data-parallelism (domainslib) for work-elision (Incremental), which is the better
trade for a tick-driven service.

## The key design decision: where state lives

`lib/kernel/handlers.ml` is **pure and stateless by design** — every handler maps
JSON params → JSON result with no retained state, so the *same* dispatch code
backs both the oneshot CLI subcommands and the `serve` daemon (ADR-007 A2).
Incremental needs a retained graph. So:

> **Introduce a stateful `Surface_state.t` that lives ONLY in the `serve`
> process** (held by the serve loop in `bin/main.ml`), reached by a NEW family of
> "stateful" RPC methods. The existing pure handlers and `dispatch` are
> untouched; the oneshot CLI keeps using only pure handlers. Statefulness is
> contained to the warm daemon and clearly delimited as a separate method
> namespace (`surface.*`).

This preserves the ADR-007 invariant for everything except a small, explicitly
stateful surface-cache subsystem that *requires* persistence to exist at all.

## Proposed architecture

```
Python (chain/spot deltas)                    OCaml serve daemon (warm)
        │  RPC: surface.set_chain {underlying, contracts}        ┌─────────────────────┐
        │  RPC: surface.set_spot  {underlying, spot}             │  Surface_state.t    │
        ├───────────────────────────────────────────────────────▶│  (Incremental graph)│
        │                                                         │                     │
        │  RPC: surface.festina {underlyings?}                    │  spot_var(u) ─┐     │
        ◀───────────────────────────────────────────────────────│  chain_var(u)─┴▶svi(u)
            { vol_term, vrp, stress_headroom } (only changed      │        │            │
              underlyings refit on stabilize)                     │        ▼            │
                                                                  │   festina_node(u)   │
                                                                  └─────────────────────┘
```

### Module sketch (`lib/trading/surface_state.ml`, new)

```ocaml
module Incr = Incremental.Make ()

type t =
  { mutable underlyings : (string, underlying_cell) Hashtbl.t
  ; observers : (string, festina_outputs Incr.Observer.t) Hashtbl.t
  }
and underlying_cell =
  { spot   : float Incr.Var.t
  ; chain  : Sibyl_ipc.Message.options_chain_contract list Incr.Var.t
  ; surface : Live_surface.underlying_surface Incr.t   (* the expensive node *)
  ; festina : festina_outputs Incr.t                   (* derived, cheap *)
  }

(* On a tick: set the Var, stabilize, read observers. Only changed cells refit. *)
val set_chain : t -> underlying:string -> contracts:... -> unit
val set_spot  : t -> underlying:string -> spot:float -> unit
val festina   : t -> underlyings:string list -> (string * festina_outputs) list
```

The `surface` node is `Incr.map2 (watch spot) (watch chain) ~f:calibrate_underlying`
— i.e. it reuses the *existing pure* `Live_surface.calibrate_underlying`
unchanged. The `festina` node maps the surface through the *existing pure*
`Festina_writer` term/vrp/stress functions. **No pricing/calibration math is
rewritten — Incremental only wraps the existing pure functions as nodes.**

### New RPC methods (added to a stateful dispatch in the serve loop only)

| Method | params | result |
|---|---|---|
| `surface.set_chain` | `{underlying, contracts:[…]}` | `{ok:true}` |
| `surface.set_spot`  | `{underlying, spot}` | `{ok:true}` |
| `surface.festina`   | `{underlyings?:[…]}` | `{surfaces:[{underlying, vol_term, vrp, stress_headroom, n_points, fit_mse}]}` |
| `surface.stats`     | `{}` | `{n_underlyings, last_stabilize_nodes_recomputed}` |

`festina-write` (oneshot) stays as-is and becomes the **cold fallback / source of
truth**; a thin warm-path variant connects to the kernel socket and calls
`surface.festina` instead of `calibrate_all`.

## Migration & safety

1. **Cold path remains source of truth.** `Live_surface.calibrate_all` and the
   oneshot `festina-write` are not removed. The warm path is additive.
2. **Warm behind a flag.** `$SIBYL_DX_WARM_SURFACE=1` (or a config key) routes
   `festina-write` through the kernel socket; default off.
3. **`warm == cold` soak gate (the real safety net).** Run both paths on the same
   chain snapshot and assert the emitted `vol_term/vrp/stress_headroom` JSON is
   **byte-identical** (or within a documented float tolerance). This is the
   ADR-005-style fail-closed gate before the warm path drives anything. Wire it as
   an integration test that feeds a recorded chain and diffs the two outputs.
4. **Determinism.** `calibrate_underlying` must be a pure function of
   `(spot, chain)` for the Incremental node to be correct — verified by the soak
   (same inputs ⇒ same node value).

## Risks / open questions

- **Graph structure changes.** Incremental Vars hold *values*; if an underlying's
  set of contracts changes (new strikes appear), we re-`set` the `chain` Var with
  the new list — the `surface` node refits, which is correct. We do *not* need to
  rebuild graph topology per tick. New underlyings appearing mid-session require
  adding a cell (graph growth) — handle in `set_chain` (create cell on first
  sight).
- **Memory.** N underlyings × (2 Vars + 2 nodes + 1 observer). A few hundred
  underlyings ⇒ low thousands of nodes — negligible.
- **Observer lifetime.** Observers pin nodes; keep one long-lived observer per
  underlying's `festina` node so the surface stays computed. Disallow unbounded
  observer churn.
- **`stabilize` cost when many ticks batch.** If Python pushes K underlyings then
  calls `surface.festina`, K surfaces refit in one stabilize — still O(changed),
  not O(all). Good.
- **Crash recovery.** Warm state is in-memory; on daemon restart the first
  `festina` call cold-fits everything (one-time), then steady-state is incremental.
  Acceptable — the cold path is always correct.

## Effort & phasing

- **Phase A** (small): `surface_state.ml` + 4 RPC methods + unit test that a
  one-underlying tick recomputes exactly one surface (mirror the PoC's node-count
  assertion). ~1 focused session.
- **Phase B** (medium): warm-path `festina-write` client + `warm == cold` soak
  integration test behind `$SIBYL_DX_WARM_SURFACE`. ~1 session.
- **Phase C** (opt-in rollout): enable on gmk paper deploy, watch the
  `surface.stats` recompute counts + festina output parity for a week, then make
  warm the default. Keep cold fallback forever.

## Dependency

Add `incremental` (v0.17.0) to `ocaml/dune-project` + the `sibyl_trading` library
`libraries` stanza. Already installed in the dev opam switch during the PoC.
