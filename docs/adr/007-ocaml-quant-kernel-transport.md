# ADR-007: OCaml Shared Quant Kernel — Transport

**Date:** 2026-05-29
**Status:** Accepted (Phases A0 + A2 shipped, incl. the shared UDS daemon; A1/A3 shipped per ADR-009/010)
**A2 update (2026-05-29):** the persistent `sibyl-dx serve` daemon landed. Request
handlers were extracted into `ocaml/lib/kernel/handlers.ml` (`Sibyl_kernel.Handlers`,
pure + unit-tested) so the one-shot `nn-forward` subcommand and the daemon share one
dispatch path. Methods now span the full pricer set: `ping`, `nn.forward`,
`price.bs`/`iv.bs`, `price.heston`/`iv.heston`, `svi.total_variance`/`svi.iv`,
`price.sabr`/`iv.sabr`, `price.american`, `price.bates`, `price.rough_heston`. Python
client: `DxKernel` / `get_kernel()` in `src/sibyl/ocaml/kernel.py` — long-lived,
lock-serialized, `select`-bounded reads, transparent rebuild-on-crash.
**A2 shared-socket update (2026-05-31):** the optional Unix-domain-socket transport
shipped. `sibyl-dx serve -socket PATH` listens on a UDS, **one OS thread per
connection** (the handlers are pure, so concurrent connections share no mutable
state), so the whole `sibyl-dx` fleet can price off ONE warm kernel instead of each
client spawning its own. `DxKernel(socket_path=…)` / `$SIBYL_DX_KERNEL_SOCK` connects
to it and **falls back to spawning a private stdio daemon** when the socket is
down/absent (latency degrades, correctness does not; on the next request after the
daemon recovers the client re-attaches to the socket and reaps the fallback —
`_reset_transport` tears down both transports so they stay mutually exclusive).
Shipped under `deploy/systemd-user/sibyl-dx-kernel.service`, off the hot path until
the fleet opts in (deploy/README.md "Shared quant-kernel activation"). Blocking
`Core_unix` sockets + `Caml_threads.Thread`, deliberately not Async (same
`printf`-shadowing rationale as the stdio loop). Hardening (after an adversarial
diff review): SIGPIPE ignored so a client hangup raises `EPIPE` on one connection
instead of killing the daemon; the accept loop backs off on error and exits
non-zero after a sustained failure run so systemd restarts a wedged listen fd
(rather than spinning a CPU, which would never trip `Restart=always`); a connection
cap bounds thread growth from a misbehaving same-user client; the socket is created
0600 fail-closed (umask before bind, not just chmod); an empty `-socket` path exits
with a message instead of crash-looping on a bad `bind`. There is deliberately **no
idle read timeout** — a healthy `DxKernel` holds its connection open and idle
between calls, so reaping idle connections would break the warm-client model; the
trust boundary is the 0600 socket (single same-user host), and the cap is the
thread-growth backstop.
**Builds on:** the OCaml DX engine (`ocaml/`), the file-IPC bridge (`ocaml/lib/ipc/bridge.ml` ↔ `src/sibyl/ipc/bridge.py`), and the existing cross-language correctness pattern (`tests/shared_test_vectors/bs_reference.json`, validated by both `src/sibyl/pricing/bs.py` and `ocaml/lib/pricing/black_scholes.ml`).

## Context

The OCaml engine owns Sibyl's production pricing and hedge-policy math: Black-Scholes,
SABR, Heston, Rough Heston, Bates, SVI surfaces, and the deep-hedger NN forward pass
(`ocaml/lib/nn/nn_inference.ml`, <100µs/forward). Until now the only OCaml↔Python channel
was **fire-and-forget file IPC** over `/tmp/sibyl-dx/*.json` — fine for the trading loop, but
it does not let Python *call* OCaml for a result.

Two costs followed from that gap:

1. **A hand-maintained NumPy twin.** `src/sibyl/trading/hedging/policy_inference.py` reimplements
   the OCaml NN forward pass (ReLU hidden + **tanh terminal**) so the Python futures host emits the
   same hedge position OCaml would. Its parity with OCaml was asserted in the docstring but only
   *tested Python-against-Python* — the two could drift in lockstep and a real hedge could fire a
   wrong lot size silently.
2. **Unreachable exotics.** OCaml's Heston/SABR/Rough-Heston/Bates pricers are invisible to Python,
   so `src/sibyl/domains/crypto/{american_pricer,vol_surface,options_implied}.py` carry weaker
   reimplementations (Gaussian BAW, scipy SVI).

## Decision

Give Python a real, synchronous way to **call** the OCaml engine, via a JSON-over-stdio contract,
rolled out in phases. The transport itself is the decision; the math stays exactly where it is.

**Transport: JSON-over-stdio CLI subcommand now → persistent `serve` daemon next. Reject FFI.**

- **A0 (this ADR, shipped): batch CLI subcommand.** `sibyl-dx nn-forward` reads one JSON request on
  stdin and writes one JSON response on stdout:
  - Request:  `{"weights": {"layers": [...]}, "normalizer": {"means": [...], "stds": [...]}?, "inputs": [[float, ...], ...]}`
  - Response: `{"outputs": [[float, ...], ...]}` (or `{"error": "<msg>"}` + exit 1)

  It funnels through `Nn_inference.of_json` — the same parser `load` uses — so file, stdin, and
  (future) socket inputs share one decoder. Python calls it through `src/sibyl/ocaml/kernel.py`
  (`call_ocaml` / `nn_forward`), which resolves the binary from `$SIBYL_DX_BIN` else
  `<repo>/ocaml/_build/default/bin/main.exe` (the path `deploy/systemd` already runs). This is the
  exact wire protocol the daemon will speak — a strict subset, not throwaway work.

- **A1 (planned): `price-batch` / `iv-batch` subcommands** dispatching to
  `Sibyl_pricing.{Black_scholes,Heston,Sabr,Bates,Rough_heston,Vol_surface}`. First use is
  *validation* (cross-check the Python hand-rolls), not migration.

- **A2 (shipped): persistent `sibyl-dx serve` daemon** — newline-delimited JSON-RPC
  (blocking `In_channel`/`Out_channel` + explicit flush, **not** Async — Async shadows `printf` with
  a buffered writer; documented at `bin/main.ml:16-19`), method dispatch via the shared
  `Sibyl_kernel.Handlers.dispatch`. Amortizes the ~30-80 ms Core process startup to sub-ms per call,
  which unblocks the per-tick hedge/market-maker hot paths. Two transports off the SAME dispatch:
  **stdio** (`serve`, one private daemon per client — the `DxKernel` default + fallback) and a
  **shared Unix-domain socket** (`serve -socket PATH`, thread-per-connection) under
  `deploy/systemd-user/sibyl-dx-kernel.service`, so one warm kernel serves the whole fleet.

- **Rejected: `ocaml-ctypes` / shared-object FFI.** Embedding the Core/Async runtime + its GC in the
  CPython address space is fragile (two runtimes, signal/scheduler conflicts), needs flexdll/`-fPIC`
  across the opam closure, and breaks the pure-Python wheel with per-platform `.so` packaging. It
  buys sub-µs latency the daemon already approaches, at multi-day yak-shave risk.

**Correctness is part of the transport.** A0 ships with a generalization of the
`bs_reference.json` golden-vector pattern to the NN: `tests/shared_test_vectors/nn_reference.json`
(net + inputs + OCaml-oracle outputs) is validated by **both** `ocaml/test/test_nn_vectors.ml`
(`dune test`) and `tests/unit/trading/hedging/test_nn_vectors.py` (pytest), and a true
cross-language test (`tests/unit/trading/hedging/test_nn_ocaml_parity.py`) runs the compiled binary
against the NumPy twin. The Python parity test **skips** when the binary is absent so opam-less CI
shards stay green; the OCaml half is enforced by `cd ocaml && dune build && dune test`.

## Consequences

**Positive**
- The twin's parity claim is now CI-enforced against the actual engine, not prose. Perturbing one
  weight in either implementation reddens exactly one side.
- One reusable client (`sibyl.ocaml.kernel`) is the single import every future call site uses, so the
  A2 daemon swap is a one-file change.
- Zero new opam/C-toolchain deps; reuses the shipped `main.exe` that systemd already runs.

**Negative / watch-items**
- A0 pays per-call process startup; it is unsuitable for the per-tick hot path. Hot-path callers
  (`market_maker.py`, `futures/equity_index_beta_hedge.py`) deliberately stay on the NumPy twin until
  A2. This is documented in `kernel.py` and `policy_inference.py`.
- Binary discovery in prod depends on `kernel.py` defaulting to the same `main.exe` path systemd runs;
  `$SIBYL_DX_BIN` overrides it.
- Float parity uses a tolerance (`rel=1e-12, abs=1e-15`), not `==` — OCaml accumulates sums
  sequentially while NumPy uses BLAS; the small reference net keeps the gap well inside tolerance, but
  a full-width golden vector (A2+) will need an empirically justified, never-loosened tolerance.

## Scope fence

A0 proves the boundary on the NN **only**. Migrating
`crypto/{options_implied,vol_surface,american_pricer}.py` to the OCaml pricers changes numerical
results feeding downstream XGBoost models and is gated behind its own ADR + back-compat validation
(roadmap A3).

## Verification

```bash
cd ocaml && dune build && dune test            # OCaml engine + test_nn_vectors (8 vectors)
echo '{"weights":{"layers":[{"weights":[[1.0,-2.0],[0.5,0.5],[-1.0,0.0]],"biases":[0.1,-0.2,0.3],"activation":"relu"},{"weights":[[0.7,-0.4,1.2]],"biases":[0.05],"activation":"tanh"}]},"inputs":[[0.5,-0.3]]}' \
  | ocaml/_build/default/bin/main.exe nn-forward   # -> {"outputs":[[0.7113937318189626]]}
uv run pytest tests/unit/trading/hedging/test_nn_vectors.py \
              tests/unit/trading/hedging/test_nn_ocaml_parity.py \
              tests/unit/trading/hedging/test_policy_inference.py -o "addopts=" -q
```

## Revisit triggers

- When a per-tick Python call site needs OCaml pricing/inference at sub-ms latency → implement A2
  (`serve` daemon) and migrate `kernel.py` from spawn to a long-lived client.
- When A1 `price-batch` validation shows the Python crypto pricers diverge materially from the OCaml
  exotics → open the A3 migration ADR.
