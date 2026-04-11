# Jane Street OCaml Libraries — Assessment for Sibyl-DX

## ADD NOW (P0)

### ppx_jane (meta-package, 33+ ppx rewriters)
- Replaces individual ppx_yojson_conv, ppx_sexp_message, ppx_compare
- Adds: ppx_let (let%bind), ppx_fields_conv (record iterators), ppx_log (lazy logging), ppx_string (interpolation), ppx_module_timer, ppx_here
- Effort: 1 dune-project change. Benefit: massive developer productivity.

### core_bench + ppx_bench
- Statistically rigorous micro-benchmarking (like Criterion)
- Inline syntax: `let%bench "BS pricing" = Black_scholes.price params`
- Essential for comparing pricing engine latencies
- Comes free with ppx_jane (ppx_bench), just add core_bench as runtime dep

### memtrace
- Statistical memory profiler, production-safe (sampling-based)
- 2 lines of code: `Memtrace.trace_if_requested ~context:"sibyl-dx" ()`
- Non-negotiable for any long-running OCaml process
- Detects: order book leaks, position history growth, WebSocket buffer growth

## ADD FOR NEW TESTS (P1)
### ppx_expect + ppx_inline_test
- Snapshot tests: "given these params, BS produces this price" — auto-update on change
- `dune promote` workflow for intentional changes
- Don't rip out alcotest — use for new tests, migrate incrementally

## ADD SELECTIVELY (P2)
### sexplib / ppx_sexp_conv
- `[@@deriving sexp, yojson]` on key types for dual-format (debugging + IPC)
- Comes free with ppx_jane

## EVALUATE FOR V2 (P3)
### Incremental + incr_map
- Real-time portfolio Greeks with O(1) updates when one position changes
- HIGH effort but essential at scale (100+ positions)
- Skip for now, revisit when position count grows

## SKIP
- async_rpc + bin_prot: Wrong for cross-language IPC (Python can't read bin_prot)
- bonsai_term: Python dashboard exists
- Owl: Maintenance risk, segfaults reported
- Zarith, HardCaml, ppx_optcomp, uopt: No use case

## dune-project Change
Remove: ppx_yojson_conv, ppx_sexp_message, ppx_compare (individually)
Add: ppx_jane (>= 0.17.0), core_bench (>= 0.17.0), memtrace (>= 0.2)
