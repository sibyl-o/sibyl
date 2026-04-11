# OCaml Ecosystem for Options Trading — Research (2026-04-11)

## Verdict: Build from scratch was correct. Add numerical infrastructure.

No reusable OCaml options pricing libraries exist. Sibyl-DX's native implementations
(BS, SVI, SABR, Heston, Rough Heston) are the right approach. LexiFi (the gold standard)
is proprietary. qcaml.com book has reference implementations but no library.

## INTEGRATE NOW (high-value packages)

| Package | Purpose | Effort |
|---------|---------|--------|
| `ppx_jane` | 33+ ppx rewriters (ppx_let, ppx_fields_conv, ppx_bench, ppx_expect) | 1 dep change |
| `core_bench` | Micro-benchmarking for pricing engines | 1 dep |
| `memtrace` | Production memory profiling (2 lines of code) | Trivial |
| `gsl` | Root finding, quadrature, special functions, statistics | Low |
| `lbfgs` | L-BFGS optimizer for vol surface calibration | Low |
| `domainslib` | OCaml 5 parallel Monte Carlo pricing | Medium |

## EVALUATE (medium-term)

| Package | Purpose | Notes |
|---------|---------|-------|
| `incremental` | Real-time incremental Greeks recomputation | High effort, essential at scale |
| `nlopt` | Derivative-free optimization (COBYLA, BOBYQA) | Complement to L-BFGS |
| `sundialsml` | ODE solvers for PDE-based pricing | For American options |
| `lacaml` | BLAS/LAPACK (if not already used) | Foundation for numerical work |
| `polymarket` (opam) | Native OCaml Polymarket client (Eio-based) | Eio vs Async compatibility |

## DO NOT ADD
- QuantLib bindings (too large, 500K LOC C++)
- Owl (maintenance risk, segfaults)
- Student projects (incomplete)
- Raven/Nx (alpha, wait 12-18 months)

## Notable Discoveries
- **qcaml.com**: 31-chapter OCaml quant finance book with implementations
- **OxCaml**: Jane Street's OCaml fork with stack allocation, SIMD — the endgame for perf
- **domainslib**: OCaml 5 multicore — parallel_for over MC simulation paths
- **LexiFi**: 300K LOC OCaml derivatives system (proprietary, but architecture reference)
